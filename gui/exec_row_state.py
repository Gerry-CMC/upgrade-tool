"""『任务执行』页**行级累加器**的纯状态操作（与 ``firmware_table_state.py`` 同模式）。

全部是接收窗口/控件、返回值的无 ``self`` 函数 —— 这样它们既不占
``RefreshMixin`` 的方法数棘轮（``tests/test_module_size_budget.py``），也可以
脱离 Qt 单独测。``RefreshMixin`` 与 ``MainWindow`` 只保留调用点。

``_exec_rows`` 是三路信号（``roster`` / ``task_progress`` / ``task_done``）共喂的
``(host_id, device_id) → 行快照`` 累加器；``_exec_host_rows`` 是按主机分组的 key
索引，行级重启覆盖判据（``_reboot_state_overrides``）是**主机级**的 ——
分组索引一次写好，执行期就不必每条事件全表扫一遍。
"""

from __future__ import annotations

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QListWidgetItem

from gui.theme import COLORS

__all__ = [
    "_event_list_labels",
    "_exec_rows_for_host",
    "_record_exec_row",
    "_refresh_execution_row",
    "_render_execution_event_list",
    "_reset_exec_rows",
]


def _record_exec_row(w, key: tuple[str, str], row: dict) -> None:
    """把一行累加进 ``w._exec_rows``，并维护 ``w._exec_host_rows`` 的主机分组索引。"""
    w._exec_rows[key] = dict(row)
    members = getattr(w, "_exec_host_rows", None)
    if members is None:
        members = w._exec_host_rows = {}
    bucket = members.get(key[0])
    if bucket is None:
        members[key[0]] = bucket = []
    if key not in bucket:
        bucket.append(key)


def _reset_exec_rows(w) -> None:
    """清空执行行累加器（``_exec_rows`` 与主机分组索引同生死）。"""
    w._exec_rows = {}
    w._exec_host_rows = {}


def _exec_rows_for_host(w, host_id: str) -> list[dict]:
    """该主机全部设备的展示用快照行（``_exec_device_row`` 口径，与整表路径一致）。

    只在行级更新里用：重启覆盖的判据是主机级的，同主机兄弟行以外一概不看。
    """
    rows = [w._exec_rows[k] for k in (getattr(w, "_exec_host_rows", None) or {}).get(host_id, ())]
    return [w._exec_device_row(item) for item in rows]


def _refresh_execution_row(w, key: tuple[str, str]) -> bool:
    """只重画 ``w._exec_rows`` 里 key 对应的那一行；表结构未就绪时返回 False。

    返回 False 说明行集合与上次渲染不一致（还没 roster / 首次进度），由调用方
    安排的 ``_schedule_exec_view_refresh`` 走整表重建。

    **单行 O(1)**——旧实现每条 ``task_progress`` 都为"画一行"把全表重建一遍
    （全量 devices 快照、全量 hostname/型号映射、全量重启覆盖扫描），64 台设备
    × 每台几十步的状态推进就是 O(N²) 的主线程账单。现在：

    * 主机名 / 型号直接对**这一行**查会话缓存（``w._cached_execution_hostnames``
      等本来只补查缺失 id，单行集合就是 O(1) 查询）；
    * 重启覆盖只看**同一主机**的兄弟行（``w._reboot_state_overrides`` 的判据按
      ``host_id`` 分组，其它主机的行不参与这一行的结果）；
    * 写入前与该行上一次的渲染签名比对，无变化一个 ``setItem`` 都不发
      （行级口径与整表路径 ``_write_execution_table`` 一致）。

    ``w`` 一般是 ``RefreshMixin`` 的宿主窗口（``MainWindow``）；签名里的行号来自
    ``w._exec_render_index``（由 :meth:`RefreshMixin._write_execution_table` 维护），
    拿不到时退回线性表里找（首帧时的兜底，开销只在首帧出现）。
    """
    row = w._exec_rows.get(key)
    render_keys = getattr(w, "_exec_render_keys", None)
    if row is None or not render_keys or key not in render_keys:
        return False
    table = w.execution_server_table
    if table.rowCount() != len(render_keys):
        return False
    index = (getattr(w, "_exec_render_index", None) or {}).get(key)
    if index is None:
        index = render_keys.index(key)
    hostnames = w._cached_execution_hostnames({row.get("host_id")})
    device_models = w._cached_execution_device_labels({row.get("device_id")})
    record = w._execution_display_record(
        w._exec_device_row(row),
        hostnames,
        device_models,
        w._reboot_state_overrides(_exec_rows_for_host(w, str(key[0] or ""))),
    )
    sig = (record["cells"], record["raw_state"], record["reason"], record["ac_wait"])
    sigs = getattr(w, "_exec_render_sigs", None) or []
    if index < len(sigs) and sigs[index] == sig:
        return True
    w._write_execution_row(
        table, index, record["cells"], record["raw_state"], record["reason"], record["ac_wait"]
    )
    while len(sigs) <= index:
        sigs.append(None)
    sigs[index] = sig
    w._exec_render_sigs = sigs
    return True


def _event_list_labels(event_list) -> list[str]:
    """事件流列表**当前可见**的行文本（签名比对用，读控件实况最可靠）。

    直接从控件读，而不是记住一份理想快照：列表还会被别处 clear（空态分支），
    控件实况才是唯一真相 —— 这也让"清空后不重建"的边界由"列表为空 == 期望为空"
    自然成立，不依赖额外的失效点。
    """
    return [event_list.item(index).text() for index in range(event_list.count())]


def _render_execution_event_list(
    event_list,
    events: list[tuple[tuple[str, str, str], str]],
    is_terminal_success,
    is_terminal_failure,
) -> None:
    """把事件流条目写进「状态概览」列表（倒序，最新在上）。

    **按内容签名跳过无变化重建**：汇总刷新是去抖合批后的高频调用，但"最近 50 条"
    经常纹丝不动（安静阶段 / 单台长刷写），每次把 50 个 ``QListWidgetItem`` 拆了
    重建（还各带一次着色）是纯浪费 —— 签名相同一步不动，内容真变了才整列表重建
    （列表短，重建也便宜）。**调用方在调用后必须继续走它后面的刷新步骤**：
    本函数不作整个刷新流程的短路点，签名未变不代表流程其余部分可跳。
    """
    top = sorted(events, key=lambda item: item[0][0], reverse=True)[:50]
    desired: list[str] = []
    desired_states: list[str] = []
    for (ts, state, text), state_label in top:
        desired.append(f"{ts[11:19] if len(ts) >= 19 else ts}　{state_label:<10}　{text}")
        desired_states.append(state)
    if _event_list_labels(event_list) == desired:
        return
    event_list.clear()
    for state, label in zip(desired_states, desired, strict=True):
        list_item = QListWidgetItem(label)
        if is_terminal_success(state):
            list_item.setForeground(QColor(COLORS["success"]))
        elif is_terminal_failure(state):
            list_item.setForeground(QColor(COLORS["danger"]))
        else:
            list_item.setForeground(QColor(COLORS["primary"]))
        event_list.addItem(list_item)
