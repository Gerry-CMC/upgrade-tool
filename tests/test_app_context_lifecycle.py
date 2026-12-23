"""AppContext 生命周期（P0-2 回归）：真缓存 + 真释放。

P0-2 是两件事：``_require_ctx`` 的 docstring 说"缓存"但每次都 ``build_context``，
以及 ``AppContext`` 根本没有 ``close()``。后果分别是"界面拿到互相打架的两个 ctx"
（``_firmware_repo`` 挂错对象 → 升级 Job 整表 NO_MATCH）和"每点一次漏一个 engine"。

顺带钉住一个**由缓存本身暴露出来的**隐患：``ctx.inventory(path)`` 旧实现是单槽缓存、
忽略入参。ctx 每次重建时看不出来，ctx 一旦被真正缓存，它就是"换了清单还读旧的"。
"""

from __future__ import annotations

from pathlib import Path

import pytest


def _write_inventory(path: Path, host_id: str, address: str) -> Path:
    path.write_text(
        f"hosts:\n  - id: {host_id}\n    address: {address}\n    username: root\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------- #
# AppContext.close()
# ---------------------------------------------------------------------- #
def test_context_close_disposes_and_is_idempotent(ctx) -> None:
    """``close()`` 必须真的释放 Database，且可以重复调用。"""
    database = ctx.db
    assert database is not None

    ctx.close()
    ctx.close()  # 幂等：第二次不能再炸

    assert ctx._db is None, "close() 之后不得还挂着已 dispose 的 Database"
    assert ctx.db is not database, "再取时必须惰性重开，而不是返回旧引擎"


def test_context_inventory_cache_is_path_keyed(ctx, tmp_path) -> None:
    """换清单文件必须读到新清单（单槽缓存在 ctx 被缓存后会读旧值）。"""
    first = _write_inventory(tmp_path / "a.yaml", "srv-a", "10.0.0.1")
    second = _write_inventory(tmp_path / "b.yaml", "srv-b", "10.0.0.2")

    assert [host.id for host in ctx.inventory(first).hosts] == ["srv-a"]
    assert [host.id for host in ctx.inventory(second).hosts] == ["srv-b"], "换了清单要读新的"
    assert [host.id for host in ctx.inventory(first).hosts] == ["srv-a"], "换回来仍命中缓存"


# ---------------------------------------------------------------------- #
# MainWindow._require_ctx 真缓存
# ---------------------------------------------------------------------- #
@pytest.fixture()
def window():
    """一个真实 MainWindow（不连真主机、不起后台线程）。"""
    pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    win = MainWindow()
    win._warns: list[str] = []
    win._warn = lambda message: win._warns.append(str(message))  # type: ignore[method-assign]
    yield win
    win._drop_ctx()


def test_require_ctx_reuses_the_same_context(window, settings_path) -> None:
    """配置路径没变 → 两次调用必须拿到**同一个**对象（旧实现每次都换新的）。"""
    window.settings_edit.setText(str(settings_path))

    first = window._require_ctx()
    second = window._require_ctx()

    assert first is not None
    assert second is first, "_require_ctx 又在重建 AppContext（P0-2）"


def test_drop_ctx_disposes_and_next_call_rebuilds(window, settings_path) -> None:
    """``_drop_ctx`` 释放旧 Database，并让下一次调用重建。"""
    window.settings_edit.setText(str(settings_path))
    first = window._require_ctx()
    assert first is not None

    window._drop_ctx()

    assert window._ctx is None
    assert first._db is None, "被丢弃的 AppContext 必须已释放 engine（否则还是漏句柄）"
    assert window._require_ctx() is not first, "上下文被丢弃后必须重建"
