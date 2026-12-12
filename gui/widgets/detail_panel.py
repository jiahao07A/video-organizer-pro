# -*- coding: utf-8 -*-
import os
import sys
import json
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QTextEdit, 
    QComboBox, QFormLayout, QScrollArea, QFrame, QCheckBox, QLayout,
    QPushButton, QMessageBox, QMenu, QToolButton
)
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from .tag_flow import TagFlowWidget
from .media_preview import MediaPreviewWidget
from .flow_layout import FlowLayout
from core.video_organizer_service import VideoOrganizerService

class DetailPanel(QWidget):
    """详情编辑面板"""
    data_changed = Signal() # 数据保存后发出的信号

    def __init__(self, service: VideoOrganizerService, parent=None):
        super().__init__(parent)
        self.service = service
        self.settings = service.settings
        self.current_video = None # 可以是单个 dict 或 list
        self.reject_write = None
        self.setup_ui()
        self.recovery_detail_btn.setEnabled(False)
        self.apply_field_preferences()

    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(15, 15, 15, 15)
        layout.setSpacing(10)

        # 批量操作提示
        self.batch_info = QLabel("")
        self.batch_info.setStyleSheet("color: #3d5afe; font-weight: bold;")
        self.batch_info.setVisible(False)
        layout.addWidget(self.batch_info)

        # 预览和详情共同滚动，避免小窗口把播放控制挤到表单下面。
        self.content_scroll = QScrollArea()
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)
        content_layout.setSizeConstraint(QLayout.SetMinimumSize)

        # 1. 素材预览区（放大）
        preview_header = QHBoxLayout()
        preview_header.addWidget(QLabel("素材预览"))
        preview_header.addStretch()
        self.field_pref_btn = QToolButton()
        self.field_pref_btn.setText("显示字段")
        self.field_pref_btn.setPopupMode(QToolButton.InstantPopup)
        self.field_pref_btn.setToolTip("选择详情区显示/隐藏的字段")
        preview_header.addWidget(self.field_pref_btn)
        content_layout.addLayout(preview_header)

        self.media_preview = MediaPreviewWidget()
        content_layout.addWidget(self.media_preview)

        # 兼容旧入口
        self.thumb_label = self.media_preview

        # 2. 表单区域
        form_container = QWidget()
        form_layout = QFormLayout(form_container)
        form_layout.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form_layout.setRowWrapPolicy(QFormLayout.WrapLongRows)
        form_layout.setLabelAlignment(Qt.AlignRight)
        
        self.filename_label = QLabel("-")
        self.filename_label.setWordWrap(True)
        self.filename_label.setStyleSheet("font-weight: bold; color: #3d5afe;")
        
        self.category_input = QComboBox()
        self.category_input.setEditable(True)
        self.category_input.addItems(self.settings.get("categories", []))
        
        self.tags_widget = TagFlowWidget()
        self.refresh_tag_completer()
        
        self.summary_input = QTextEdit()
        self.summary_input.setMaximumHeight(100)
        
        self.transcript_input = QTextEdit()
        self.transcript_input.setPlaceholderText("音频转录文本...")
        
        self._field_rows = {}
        self._field_rows["filename"] = form_layout.rowCount()
        form_layout.addRow("文件名:", self.filename_label)
        self.management_label = QLabel()
        self.management_label.setWordWrap(True)
        self.management_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form_layout.addRow('入库信息:', self.management_label)
        self.recovery_detail_btn = QPushButton("分析失败详情与历史")
        self.recovery_detail_btn.clicked.connect(self.show_recovery_history)
        form_layout.addRow("分析恢复:", self.recovery_detail_btn)

        self._field_rows["category"] = form_layout.rowCount()
        form_layout.addRow("分类:", self.category_input)
        self._field_rows["tags"] = form_layout.rowCount()
        form_layout.addRow("标签:", self.tags_widget)
        self._field_rows["summary"] = form_layout.rowCount()
        form_layout.addRow("摘要:", self.summary_input)
        self._field_rows["transcription"] = form_layout.rowCount()
        form_layout.addRow("转录:", self.transcript_input)
        self._form_layout = form_layout
        
        content_layout.addWidget(form_container)
        self.content_scroll.setWidget(content)
        layout.addWidget(self.content_scroll, 1)

        # 批量设置
        self.merge_tags_cb = QCheckBox("合并标签 (不覆盖原有标签)")
        self.merge_tags_cb.setChecked(False)
        layout.addWidget(self.merge_tags_cb)

        # 3. 保存按钮
        btn_layout = FlowLayout(margin=0, spacing=8)
        self.save_btn = QPushButton("保存修改")
        self.save_btn.setObjectName("primary_button")
        self.save_btn.setFixedHeight(40)
        self.save_btn.setEnabled(False)
        self.save_btn.clicked.connect(self.save_changes)
        
        self.export_tags_btn = QPushButton("导出标签云")
        self.export_tags_btn.setFixedHeight(40)
        self.export_tags_btn.clicked.connect(self.export_tag_cloud)

        self.ai_rec_btn = QPushButton("AI 推荐标签")
        self.ai_rec_btn.setFixedHeight(40)
        self.ai_rec_btn.clicked.connect(self.run_ai_recommendation)
        self.ai_rec_btn.setEnabled(False)

        self.storyboard_btn = QPushButton("生成故事板")
        self.storyboard_btn.setFixedHeight(40)
        self.storyboard_btn.clicked.connect(self.generate_storyboard)
        self.storyboard_btn.setEnabled(False)
        
        btn_layout.addWidget(self.save_btn)
        btn_layout.addWidget(self.ai_rec_btn)
        btn_layout.addWidget(self.storyboard_btn)
        btn_layout.addWidget(self.export_tags_btn)
        layout.addLayout(btn_layout)

        self._build_field_pref_menu()

    def _build_field_pref_menu(self):
        menu = QMenu(self)
        prefs = (self.settings.get("ui_preferences") or {}).get("detail_fields_visible") or {}
        defaults = {
            "filename": True,
            "category": True,
            "tags": True,
            "summary": True,
            "transcription": True,
        }
        self._field_actions = {}
        labels = {
            "filename": "文件名",
            "category": "分类",
            "tags": "标签",
            "summary": "摘要",
            "transcription": "转录",
        }
        for key, lab in labels.items():
            act = menu.addAction(lab)
            act.setCheckable(True)
            act.setChecked(prefs.get(key, defaults[key]))
            act.toggled.connect(lambda checked, k=key: self._on_field_pref(k, checked))
            self._field_actions[key] = act
        self.field_pref_btn.setMenu(menu)

    def _on_field_pref(self, key: str, visible: bool):
        prefs = self.settings.setdefault("ui_preferences", {})
        fields = prefs.setdefault("detail_fields_visible", {})
        fields[key] = visible
        try:
            from core.video_organizer_service import SettingsManager
            SettingsManager.save_settings(self.settings, self.service.db)
        except Exception:
            pass
        self.apply_field_preferences()

    def apply_field_preferences(self):
        prefs = (self.settings.get("ui_preferences") or {}).get("detail_fields_visible") or {}
        mapping = {
            "filename": self.filename_label,
            "category": self.category_input,
            "tags": self.tags_widget,
            "summary": self.summary_input,
            "transcription": self.transcript_input,
        }
        for key, widget in mapping.items():
            show = prefs.get(key, True)
            widget.setVisible(show)
            # 隐藏对应标签
            label = self._form_layout.labelForField(widget)
            if label:
                label.setVisible(show)

    def export_tag_cloud(self):
        """导出标签统计报告 (标签云入口)"""
        videos = self.service.filter_processable_rows(self.service.get_all_videos())
        if not videos:
            QMessageBox.warning(self, "警告", "没有视频数据可导出。")
            return
            
        # 统计标签
        tag_counts = {}
        for v in videos:
            for t in v.get("tags", []):
                tag_counts[t] = tag_counts.get(t, 0) + 1
        
        if not tag_counts:
            QMessageBox.warning(self, "警告", "没有发现任何标签。")
            return
            
        # 排序
        sorted_tags = sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)
        
        # 简单生成文本报告
        report = "标签使用频率统计 (Top 50):\n\n"
        for tag, count in sorted_tags[:50]:
            report += f"{tag}: {count}\n"
            
        # 也可以尝试保存为文件
        from PySide6.QtWidgets import QFileDialog
        file_path, _ = QFileDialog.getSaveFileName(self, "保存标签统计", "", "Text Files (*.txt);;CSV Files (*.csv)")
        if file_path:
            try:
                with open(file_path, "w", encoding="utf-8") as f:
                    if file_path.endswith(".csv"):
                        f.write("Tag,Count\n")
                        for tag, count in sorted_tags:
                            f.write(f"{tag},{count}\n")
                    else:
                        f.write(report)
                QMessageBox.information(self, "成功", f"统计报告已保存至: {file_path}")
            except Exception as e:
                QMessageBox.critical(self, "错误", f"保存失败: {e}")

    def run_ai_recommendation(self):
        """运行 AI 标签推荐"""
        if not self.current_video or isinstance(self.current_video, list):
            return
        if self.current_video.get('duplicate_of') or self.current_video.get('fingerprint_state') == 'review':
            return
            
        if not self.ai_rec_btn.isEnabled():
            return
        from ..workers.io_worker import run_io_job
        video = self.current_video
        current_tags = list(self.tags_widget.tags)
        self.ai_rec_btn.setText("推荐中...")
        self.ai_rec_btn.setEnabled(False)
        
        def on_fail(message):
            self._refresh_actions()
            if self.current_video is video:
                QMessageBox.warning(self, "标签推荐失败", message)

        def on_finished(recs):
            self._refresh_actions()
            if self.current_video is not video:
                return
            recs = [r for r in (recs or []) if isinstance(r, dict) and isinstance(r.get("tag"), str) and r["tag"].strip()]
            if not recs:
                QMessageBox.information(self, "结果", "未找到相关的标签推荐。")
                return
                
            # 弹出选择对话框
            rec_texts = [f"{r['tag']} ({r.get('reason', '')})" for r in recs]
            from PySide6.QtWidgets import QInputDialog
            item, ok = QInputDialog.getItem(self, "AI 标签推荐", "选择要添加的标签:", rec_texts, 0, False)
            if ok and item in rec_texts and self.current_video is video:
                tag_name = recs[rec_texts.index(item)]["tag"].strip()
                if tag_name not in self.tags_widget.tags:
                    self.tags_widget.add_tag_chip(tag_name)
                    self.tags_widget.tags_changed.emit(self.tags_widget.tags)

        self.storyboard_btn.setEnabled(False)
        ai = self.service.ai
        run_io_job(self, fn=lambda: ai.recommend_tags(current_tags), on_ok=on_finished, on_fail=on_fail)

    def generate_storyboard(self):
        """为当前视频生成故事板"""
        if not self.current_video or isinstance(self.current_video, list):
            return
            
        path = self.current_video.get("path")
        if not path or not self.storyboard_btn.isEnabled():
            return
        
        from PySide6.QtWidgets import QFileDialog
        out_path, _ = QFileDialog.getSaveFileName(self, "保存故事板", os.path.splitext(path)[0] + "_storyboard.pdf", "PDF Files (*.pdf);;Image Files (*.jpg *.png)")
        
        if out_path:
            from ..workers.io_worker import run_io_job

            def job():
                return self.service.generate_storyboard(path, out_path)

            def on_ok(success):
                self._refresh_actions()
                if success:
                    QMessageBox.information(self, "成功", f"故事板已生成并保存至:\n{out_path}")
                else:
                    QMessageBox.critical(self, "失败", "故事板生成失败，请检查日志。")

            def on_fail(msg):
                self._refresh_actions()
                QMessageBox.critical(self, "失败", msg or "故事板生成失败")

            self.storyboard_btn.setEnabled(False)
            self.ai_rec_btn.setEnabled(False)
            run_io_job(
                self, fn=job, on_ok=on_ok, on_fail=on_fail,
                busy_message="正在生成故事板…",
            )

    def on_thumb_double_click(self, event):
        """兼容右键播放：切换素材预览播放。"""
        if hasattr(self, "media_preview") and self.media_preview:
            self.media_preview.toggle_play()

    def show_recovery_history(self):
        if not isinstance(self.current_video, dict):
            return
        from gui.widgets.recovery_controls import AnalysisFailureCenterDialog
        AnalysisFailureCenterDialog(self.service, paths=[self.current_video.get("path")], parent=self).exec()

    @staticmethod
    def _editable(row):
        return not row.get("duplicate_of") and row.get("fingerprint_state") != "review"

    def _refresh_actions(self):
        single = isinstance(self.current_video, dict)
        busy = getattr(self, "_io_worker", None) is not None
        enabled = single and self._editable(self.current_video) and not busy
        if not busy:
            self.ai_rec_btn.setText("AI 推荐标签")
        self.ai_rec_btn.setEnabled(enabled)
        self.storyboard_btn.setEnabled(enabled)
        self.recovery_detail_btn.setEnabled(single)
        if not single:
            self.recovery_detail_btn.setText("分析失败详情与历史")

    def clear_video_data(self):
        self.current_video = None
        self.save_btn.setEnabled(False)
        self._refresh_actions()
        self.batch_info.hide()
        self.filename_label.setText("-")
        self.management_label.clear()
        self.management_label.setToolTip("")
        self.category_input.setCurrentText("")
        self.tags_widget.input_field.clear()
        self.tags_widget.set_tags([])
        self.tags_widget.setToolTip("")
        self.summary_input.clear()
        self.transcript_input.clear()
        self.media_preview.set_media(None)

    def load_video_data(self, video_data):
        """填充数据到面板，支持单选或多选"""
        self.tags_widget.input_field.clear()
        self.management_label.setToolTip("")
        self.tags_widget.setToolTip("")
        if isinstance(video_data, list):
            if not isinstance(self.current_video, list):
                self.merge_tags_cb.setChecked(True)
            self.management_label.clear()
            self.current_video = video_data
            self._refresh_actions()
            count = sum(self._editable(row) for row in video_data)
            skipped = len(video_data) - count
            suffix = f"，跳过 {skipped} 个副本或待核对项" if skipped else ""
            self.batch_info.setText(f"正在批量编辑 {count} 个视频{suffix}")
            self.batch_info.setVisible(True)
            self.save_btn.setEnabled(count > 0)
            
            self.filename_label.setText("多个视频...")
            self.category_input.setCurrentText("")
            self.tags_widget.set_tags([])
            self.summary_input.setPlainText("(批量模式不支持修改摘要)")
            self.summary_input.setEnabled(False)
            self.transcript_input.setPlainText("(批量模式不支持修改转录)")
            self.transcript_input.setEnabled(False)
            if hasattr(self, "media_preview"):
                self.media_preview.set_media(None)
            return

        # 单选模式
        if not isinstance(self.current_video, dict):
            self.merge_tags_cb.setChecked(False)
        self.current_video = video_data
        self.batch_info.setVisible(False)
        self._refresh_actions()
        self.summary_input.setEnabled(True)
        self.transcript_input.setEnabled(True)
        
        self.filename_label.setText(video_data.get("filename", "-"))
        from core.media_registry import management_label
        from core.watch_config import normalize_watch_config
        task_names = {task['id']: task['name'] for task in normalize_watch_config(self.service.settings.get('processing', {}).get('media_watch', {}))['directories']}
        self.management_label.setText(management_label(video_data, task_names) + '\n任务：' + str(task_names.get(video_data.get('source_task_id'), video_data.get('source_task_id')) or '—') + '\n批次：' + str(video_data.get('source_batch_id') or '—'))
        if video_data.get('duplicate_group'):
            members = self.service.db.execute_query('SELECT id,path,content_version FROM videos WHERE file_hash=? ORDER BY id', (video_data['duplicate_group'],))
            self.management_label.setToolTip('\n'.join(f"入库 #{row['id']} · 内容版本 {row['content_version']} · {row['path']}" for row in members))
        else:
            self.management_label.setToolTip('')
        if video_data.get('duplicate_of'):
            originals = self.service.db.execute_query('SELECT path FROM videos WHERE id=?', (video_data['duplicate_of'],))
            self.management_label.setText(self.management_label.text() + '\n原记录：' + (originals[0]['path'] if originals else '原记录已取消入库'))
        self.save_btn.setEnabled(self._editable(video_data))
        from core.analysis_failures import failure_state_label
        recovery_state = video_data.get("recovery_state")
        self.recovery_detail_btn.setText((failure_state_label(recovery_state) if recovery_state else "分析失败详情") + " · 查看历史与处理")
        
        # 设置分类
        cat = video_data.get("category", "Other")
        idx = self.category_input.findText(cat)
        if idx >= 0:
            self.category_input.setCurrentIndex(idx)
        else:
            self.category_input.setCurrentText(cat)
            
        # 设置标签及其颜色 (V5.0)
        tags = video_data.get("tags", [])
        if isinstance(tags, str):
            try: tags = json.loads(tags)
            except: pass
            
        # 根据 5 分类体系自动分配颜色 (C1-C4 区分)
        colors = {}
        icons = {} # V6.0 Icons support
        cat_color_map = {
            "mood": "#E91E63",    # C1: 粉红
            "subject": "#2196F3", # C2: 蓝色
            "location": "#4CAF50",# C3: 绿色
            "action": "#FF9800",  # C4: 橙色
            "custom": "#757575"   # C5: 灰色
        }
        
        tag_to_cat = {}
        lib_icons = {} # Tag Name -> Icon
        
        if self.service.db:
            tags_detail = self.service.db.get_tags_detail()
            for t in tags_detail:
                lib_icons[t["tag_name"]] = t.get("icon")

        if hasattr(self.service, "tag_config") and self.service.tag_config:
            for group in self.service.tag_config.get("tag_groups", []):
                cat_id = group["id"]
                for t_def in group.get("tags", []):
                    t_name = t_def.get("name") if isinstance(t_def, dict) else t_def
                    tag_to_cat[t_name] = cat_id
                    if isinstance(t_def, dict) and t_def.get("icon"):
                        lib_icons[t_name] = t_def.get("icon")
        
        groups = {}
        for t in tags:
            cat_id = tag_to_cat.get(t, "custom")
            colors[t] = cat_color_map.get(cat_id, "#757575")
            icons[t] = lib_icons.get(t)
            groups[t] = cat_id

        # 拼写检查：经 service 门面委托 TagProcessor，失败不阻断详情加载
        misspelled_suggestions = {}
        if hasattr(self.service, "check_spelling"):
            misspelled_suggestions = self.service.check_spelling(tags) or {}
        elif hasattr(self.service, "tag_processor"):
            try:
                misspelled_suggestions = self.service.tag_processor.check_spelling(tags) or {}
            except Exception:
                misspelled_suggestions = {}

        try:
            theme = "dark"
            if hasattr(self.service, "settings"):
                theme = (
                    self.service.settings.get("ui_preferences", {}) or {}
                ).get("theme", "dark") or "dark"
            if hasattr(self.tags_widget, "set_theme"):
                self.tags_widget.set_theme("light" if theme == "light" else "dark")
        except Exception:
            pass

        self.tags_widget.set_tags(
            tags,
            colors=colors,
            misspelled_tags=list(misspelled_suggestions.keys()),
            icons=icons,
            groups=groups,
        )
        
        # 如果有拼写错误，在标签栏显示一个小提示
        if misspelled_suggestions:
            tips = "拼写纠错建议: " + ", ".join([f"'{k}'->'{v}'" for k, v in misspelled_suggestions.items()])
            self.tags_widget.setToolTip(tips)
        else:
            self.tags_widget.setToolTip("")

        self.summary_input.setPlainText(video_data.get("summary", ""))
        self.transcript_input.setPlainText(video_data.get("transcription", ""))
        
        # 素材预览
        path = video_data.get("path")
        if hasattr(self, "media_preview"):
            self.media_preview.set_media(path)

    def save_changes(self):
        """保存修改到数据库"""
        if not self.current_video or not self.save_btn.isEnabled():
            return
        if self.reject_write and self.reject_write():
            return
            
        # 获取输入
        new_category = self.category_input.currentText()
        self.tags_widget.add_tag_from_input()
        new_tags = list(self.tags_widget.tags)
        merge_tags = self.merge_tags_cb.isChecked()
        
        try:
            updates = {"status": "edited"}
            if new_tags or not merge_tags:
                updates["tags"] = new_tags
            if isinstance(self.current_video, list):
                if new_category:
                    updates["category"] = new_category
                paths = [row["path"] for row in self.current_video if self._editable(row)]
                count = self.service.edit_video_metadata(paths, updates, merge_tags=merge_tags)
                message = f"已更新 {count} 个视频，跳过 {len(self.current_video) - count} 个。"
            else:
                updates.update(category=new_category, summary=self.summary_input.toPlainText(),
                               transcription=self.transcript_input.toPlainText())
                count = self.service.edit_video_metadata([self.current_video["path"]], updates, merge_tags=merge_tags)
                message = "视频信息已保存。"
            if count:
                QMessageBox.information(self, "成功", message)
            else:
                QMessageBox.warning(self, "未保存", "所选素材为副本或内容变化待核对，请刷新后检查。")
            self.data_changed.emit()
        except Exception as e:
            QMessageBox.critical(self, "错误", f"保存失败: {str(e)}")

    def refresh_tag_completer(self):
        """刷新标签自动补全列表"""
        # 从设置中获取维度标签
        all_tags = []
        for tags in self.settings.get("tag_dimensions", {}).values():
            all_tags.extend(tags)
        
        # 也可以从数据库获取已有的标签
        self.tags_widget.set_completer(list(set(all_tags)))
