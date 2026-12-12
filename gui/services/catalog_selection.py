"""工作台与素材库共享的选择和筛选显示规则。"""
from dataclasses import replace

from PySide6.QtCore import QItemSelection, QItemSelectionModel, QSignalBlocker

from core.analysis_targets import path_status_key
from gui.models.video_table import COL_FILENAME


def catalog_targets(page, scope_paths=None):
    snapshot = page.service.resolve_operation_target_snapshot(
        page._get_selected_paths(), page._get_visible_paths(), scope_paths=scope_paths,
    )
    if not snapshot.selected_paths:
        return snapshot
    # 输入筛选条件后，上一页可能仍在显示。保留选中来源，交集为空时禁止回退到全部。
    visible = {path_status_key(path) for path in snapshot.visible_paths}
    targets = tuple(path for path in snapshot.target_paths if path_status_key(path) in visible)
    return replace(snapshot, target_paths=targets)


def switch_catalog_view(page, card: bool):
    # 列表选择整行，卡片只选择文件名列。只同步一次，避免触发详情重载。
    source, target = (page.table_view, page.card_view) if card else (page.card_view, page.table_view)
    if (page.view_stack.currentWidget() == page.card_view) == card:
        return
    selection = QItemSelection()
    for span in source.selectionModel().selection():
        if span.left() <= COL_FILENAME <= span.right():
            selection.select(page.proxy_model.index(span.top(), COL_FILENAME),
                             page.proxy_model.index(span.bottom(), COL_FILENAME))
    flags = QItemSelectionModel.ClearAndSelect
    if not card:
        flags |= QItemSelectionModel.Rows
    model = target.selectionModel()
    with QSignalBlocker(model):
        model.select(selection, flags)
        current = source.currentIndex().siblingAtColumn(COL_FILENAME)
        model.setCurrentIndex(current, QItemSelectionModel.NoUpdate)
    page.view_stack.setCurrentIndex(int(card))
    page.view_switch_btn.setText("切换列表" if card else "切换视图")
    target.viewport().update()
    if current.isValid():
        target.scrollTo(current)
    page._refresh_operation_target_summary()


def filter_summary(params):
    for key, value in params.items():
        if key in ("alias_map", "tag_match_mode") or (key == "summary_empty" and value == "any"):
            continue
        if isinstance(value, str):
            value = value.strip()
        if value:
            return "筛选已启用"
    return "未筛选"
