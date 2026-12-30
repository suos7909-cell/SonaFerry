"""Native implementation of the accepted liquid-glass workspace.

The existing controller owns every audio/account/download widget. Reparenting
those widgets preserves their signals, gating and persisted route identities.
"""
from pathlib import Path

from PySide6.QtCore import QPropertyAnimation, Qt
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QFormLayout, QGraphicsOpacityEffect,
    QHBoxLayout, QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

from .appearance import AppearanceStore, motion_enabled
from .branding import ENGLISH_WORDMARK, SLOGAN, WORDMARK, mark_path
from .domain import app_root
from .liquid_widgets import GlassCheckBox, GlassPanel, LiquidBackdrop
from .responsive_ui import AdaptiveGrid, FlowLayout
from .theme import stylesheet


def helpers():
    from .ui import button, label, VoiceArt
    return button, label, VoiceArt


def box(*, spacing=12):
    widget = QWidget()
    widget.setMinimumWidth(0)
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    return widget, layout


def panel(title='', kind='card', padding=20):
    _, label, _ = helpers()
    frame = GlassPanel(kind)
    body = QVBoxLayout(frame)
    body.setContentsMargins(padding, padding, padding, padding)
    body.setSpacing(12)
    if title:
        body.addWidget(label(title, 'section', True))
    return frame, body


def promotion(title, text, action, callback):
    button, label, _ = helpers()
    frame, body = panel(kind='promotion', padding=19)
    body.addStretch(1)
    body.addWidget(label(title, 'section', True))
    body.addWidget(label(text, 'muted', True))
    body.addWidget(button(action, callback, 'secondary'), 0, Qt.AlignLeft)
    body.addStretch(1)
    frame.setMinimumHeight(125)
    return frame


def field(body, title, widget):
    _, label, _ = helpers()
    body.addWidget(label(title, 'muted', True))
    widget.setMinimumWidth(0)
    if isinstance(widget, QComboBox):
        widget.setMinimumContentsLength(12)
        widget.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    body.addWidget(widget)


def aligned_page(window, name, main_title, rail_title, main, rail):
    _, label, _ = helpers()
    left, left_layout = box()
    right, right_layout = box()
    left_heading = label(main_title, 'columnHeading')
    right_heading = label(rail_title, 'columnHeading')
    height = max(left_heading.sizeHint().height(), right_heading.sizeHint().height())
    left_heading.setMinimumHeight(height)
    right_heading.setMinimumHeight(height)
    left_layout.addWidget(left_heading)
    left_layout.addWidget(main, 1)
    right_layout.addWidget(right_heading)
    right_layout.addWidget(rail, 1)
    columns = AdaptiveGrid([(760, 2)], spacing=16, stretches=[3, 1])
    columns.set_widgets([left, right])
    page, layout = box()
    layout.addWidget(columns)
    window.liquid_columns[name] = dict(grid=columns, main=main, rail=rail,
                                     headings=(left_heading, right_heading))
    return page


def workbench(window):
    button, label, _ = helpers()
    w = window
    main, left = box()
    rail, right = box()
    hero, hero_body = panel(kind='hero')
    hero_body.addWidget(label('当前音色 / YOUR VOICE', 'eyebrow'))
    row = QHBoxLayout()
    row.setSpacing(18)
    text, text_body = box(spacing=9)
    text_body.addWidget(w.hero_name)
    text_body.addWidget(w.hero_description)
    text_body.addWidget(w.hero_badge, 0, Qt.AlignLeft)
    actions = FlowLayout()
    actions.addWidget(button('试听音色', lambda: w.preview_voice(w.selected)))
    actions.addWidget(button('切换音色 →', lambda: w.show_page(1), 'quiet'))
    text_body.addLayout(actions)
    row.addWidget(text, 1)
    w.hero_art.setFixedSize(118, 118)
    row.addWidget(w.hero_art)
    hero_body.addLayout(row)
    left.addWidget(hero)
    tuning, tune = panel('声音塑形')
    controls = AdaptiveGrid([(480, 2)], spacing=18)
    controls.set_widgets([w.pitch, w.formant, w.rms_mix, w.output_gain])
    tune.addWidget(controls)
    protection = AdaptiveGrid([(480, 2)], spacing=16)
    context, context_body = box(spacing=7)
    field(context_body, '咬字清晰度', w.content_context)
    guards, guards_body = box(spacing=8)
    guards_body.addWidget(w.tail_protection)
    guards_body.addWidget(w.pitch_protection)
    protection.set_widgets([context, guards])
    tune.addWidget(protection)
    preset_row = FlowLayout()
    preset_row.addWidget(w.profile)
    preset_row.addWidget(button('保存预设', w.save_preset))
    preset_row.addWidget(button('重置', w.reset_tuning, 'quiet'))
    tune.addLayout(preset_row)
    left.addWidget(tuning)
    noise, noise_body = panel('降噪与保护')
    noise_columns = AdaptiveGrid([(560, 2)], spacing=17)
    basic, basic_body = box()
    for control in (w.denoise_strength, w.input_noise, w.output_noise, w.denoise_hint):
        basic_body.addWidget(control)
    enhanced, enhanced_body = box()
    if w.noise_rack_panel is not None:
        enhanced_body.addWidget(w.noise_rack_panel)
    else:
        enhanced_body.addWidget(label('当前方案沿用原麦克风降噪。', 'muted', True))
    noise_columns.set_widgets([basic, enhanced])
    noise_body.addWidget(noise_columns)
    left.addWidget(noise)
    left.addWidget(promotion('清晰开口，从稳定近讲开始',
        '先录一小段回听，再找到适合自己的声线与响度。', '录制与回听', w.toggle_record), 1)

    route, route_body = panel('输入与输出', padding=17)
    for title_widget, widget in ((w.route_mode_label, w.route_mode),
        (label('实体麦克风', 'muted'), w.mic),
        (w.output_label, w.output), (w.output_route_label, w.output_route),
        (label('耳机监听 · 可选', 'muted'), w.monitor)):
        route_body.addWidget(title_widget)
        widget.setMinimumWidth(0)
        widget.setMinimumContentsLength(10)
        route_body.addWidget(widget)
        if widget is w.mic:
            route_body.addWidget(w.input_identity_hint)
    route_body.addWidget(w.audio_advanced_toggle)
    for widget in (w.hostapi_label, w.hostapi, w.route_diagnostic,
                   w.recommended_audio_button, w.virtual_hint, w.copy_obs_input_button,
                   w.endpoint_alias_note, w.endpoint_alias_retry):
        route_body.addWidget(widget)
    route_body.addWidget(w.auto_route_button)
    route_actions = FlowLayout()
    route_actions.addWidget(w.refresh_button)
    route_actions.addWidget(button('OBS / 游戏接入', w.show_routing_guide))
    route_body.addLayout(route_actions)
    right.addWidget(route)
    levels, levels_body = panel('输出与录制', padding=17)
    for widget in (w.infer_label, w.wave, w.output_meter, w.health_label, w.level_label,
                   w.record_button, w.action_note):
        levels_body.addWidget(widget)
    right.addWidget(levels)
    right.addWidget(promotion('让应用收到你的新声音',
        'CABLE Input 是声域的发送端；OBS 与游戏选择配对的 CABLE Output。',
        '查看接入说明', w.show_routing_guide), 1)
    # Controller state remains authoritative; the toolbar presents its one action.
    for control in (w.start_button, w.stop_button):
        control.setParent(w)
        control.hide()
    return aligned_page(w, 'work', '声音控制', '线路配置', main, rail)


def library(window):
    button, label, VoiceArt = helpers()
    w = window
    main, left = box()
    rail, right = box()
    left.addWidget(promotion('每一种声线，都有自己的样子。',
        '沿用原有角色音色，试听后找到适合聊天、直播和创作的声音。',
        '查看软件说明', lambda: w.show_page(2)))
    filters = FlowLayout()
    for item in w.collection_buttons.values():
        filters.addWidget(item)
    left.addLayout(filters)
    search_row = QHBoxLayout()
    search_row.addWidget(w.search, 1)
    search_row.addWidget(w.library_filter)
    left.addLayout(search_row)
    sync_row = FlowLayout()
    for item in (w.catalog_sync_button, w.download_cancel_button):
        sync_row.addWidget(item)
    left.addLayout(sync_row)
    left.addWidget(w.catalog_status)
    w.library_cards.breakpoints = [(480, 2), (770, 3)]
    left.addWidget(w.library_cards)
    left.addWidget(w.library_empty)
    paging = FlowLayout()
    for item in (w.library_previous, w.library_page_label, w.library_next):
        paging.addWidget(item)
    left.addLayout(paging)
    left.addWidget(w.model_status)
    left.addWidget(promotion('把喜欢的声音，留在收藏夹',
        '已下载、收藏与私人备注，帮你更快找到常用声线。',
        '查看收藏', lambda: w.change_collection('favorites')), 1)
    detail, detail_body = panel(padding=17)
    w.library_detail_art = VoiceArt()
    w.library_detail_art.setMinimumHeight(200)
    w.library_detail_art.setMaximumHeight(245)
    detail_body.addWidget(w.library_detail_art)
    w.library_detail_name = label('', 'section', True)
    w.library_detail_description = label('', 'muted', True)
    detail_body.addWidget(w.library_detail_name)
    detail_body.addWidget(w.library_detail_description)
    detail_body.addWidget(button('试听当前音色', lambda: w.preview_voice(w.selected)))
    detail_body.addWidget(button('收藏 / 取消收藏', lambda: w.toggle_favorite(w.selected), 'quiet'))
    detail_body.addWidget(button('添加 / 编辑备注', lambda: w.edit_model_note(w.selected), 'quiet'))
    field(detail_body, '试听输出 · 耳机 / 音箱', w.preview_output)
    detail_actions = FlowLayout()
    detail_actions.addWidget(button('刷新试听设备', w.refresh_preview_outputs))
    detail_actions.addWidget(button('停止试听', w.stop_preview))
    detail_body.addLayout(detail_actions)
    right.addWidget(detail)
    right.addWidget(promotion('更多声线，更多表达。',
        '全部音色都已就绪。每次开口，都能找到适合此刻的风格。',
        '查看软件说明', lambda: w.show_page(2)), 1)
    right.addWidget(promotion('听感问题，先看说明',
        '音色使用与线路设置问题，设置页可导出诊断信息，再附到项目仓库 Issue。', '导出诊断信息', w.export_diagnostics))
    return aligned_page(w, 'library', '音色浏览', '当前声线与试听', main, rail)


def membership(window):
    button, label, _ = helpers()
    w = window
    main, left = box()
    rail, right = box()
    hero, body = panel(kind='hero', padding=22)
    body.addWidget(label('OPEN SOURCE', 'eyebrow'))
    body.addWidget(label('全部音色、全部功能，对所有人开放', 'section'))
    body.addWidget(label('打开即用：音色点开就切换，调音与录音功能全部开放。', 'muted', True))
    for text in ['音色库中的全部音色都已就绪，随点随用',
                 '高级调音、个人预设与处理后录音全部开放',
                 '全部处理都在本机完成，不联网校验']:
        body.addWidget(label('✓  ' + text, 'muted', True))
    body.addWidget(w.license_status)
    body.addStretch(1)
    left.addWidget(hero, 1)
    about, about_body = panel('关于开源发布')
    about_body.addWidget(label('本项目完全开源：源码、构建脚本与文档全部公开，可自行构建、改动与再分发。', 'muted', True))
    left.addWidget(about, 1)
    local, local_body = panel('音频只在本机处理')
    local_body.addWidget(label('变声在你的电脑显卡上运行，麦克风音频不上传到任何服务器，运行期也不需要联网校验。', 'muted', True))
    right.addWidget(local, 1)
    right.addWidget(promotion('声音的事，有人帮你调。',
        '音频配置与报错排查可随时交流，无需任何权限校验。',
        '咨询 / 求助', w.open_support), 1)
    right.addWidget(promotion('把喜欢的声线收好',
        '全部音色均已解锁，可自由收藏、备注与切换。',
        '管理音色收藏', lambda: w.show_page(1)))
    return aligned_page(w, 'membership', '关于软件', '关于开源', main, rail)



def settings(window, old_page):
    button, label, _ = helpers()
    w = window
    main, left = box()
    rail, right = box()
    for anchor in (w.component_choice, w.preset_choice, w.log_view):
        left.addWidget(anchor.parentWidget())
    appearance, appearance_body = panel('外观与动效')
    w.reduce_motion = GlassCheckBox('减少动态效果')
    w.reduce_transparency = GlassCheckBox('减少透明度')
    w.reduce_motion.setChecked(w.appearance_store.reduced_motion)
    w.reduce_transparency.setChecked(w.appearance_store.reduced_transparency)
    w.reduce_motion.toggled.connect(lambda value: set_appearance(w, reduced_motion=value))
    w.reduce_transparency.toggled.connect(lambda value: set_appearance(w, reduced_transparency=value))
    appearance_body.addWidget(w.reduce_motion)
    appearance_body.addWidget(w.reduce_transparency)
    appearance_body.addWidget(label('开关滑动与按钮高光仅在界面线程运行；减少动态效果时停止这些动画。', 'muted', True))
    left.insertWidget(1, appearance)
    left.addWidget(promotion('让好听，也保持好用。',
        '降噪与线路配置在工作台常驻，点击右上方“线路配置”即可返回调整。',
        '查看线路配置', lambda: w.show_page(0)), 1)
    connection, connection_body = panel('音频连接')
    w.connection_summary = label('', 'muted', True)
    w.connection_summary.setTextFormat(Qt.PlainText)
    connection_body.addWidget(w.connection_summary)
    connection_body.addWidget(button('返回工作台调整', lambda: w.show_page(0)))
    right.addWidget(connection)
    right.addWidget(promotion('开始前，先检查三步',
        '1. 选择实际讲话的实体麦克风。\n2. 确认发送端与应用接收端对应。\n3. 录一小段回听，再调整音调与响度。',
        '查看接入说明', w.show_routing_guide))
    right.addWidget(promotion('把线路调好，把声音留给你。',
        '音频配置或运行异常，可导出诊断信息并附到项目仓库 Issue。',
        '导出诊断信息', w.export_diagnostics), 1)
    return aligned_page(w, 'settings', '常用设置', '连接与帮助', main, rail)


def upgrade_window(window):
    button, label, _ = helpers()
    w = window
    w.appearance_store = AppearanceStore(w.store.root)
    w.liquid_columns = {}
    old_root = w.takeCentralWidget()
    old_scrolls = [w.pages.widget(i) for i in range(4)]
    old_pages = [scroll.widget() for scroll in old_scrolls]
    new_pages = [workbench(w), library(w), membership(w), settings(w, old_pages[3])]
    for scroll in old_scrolls:
        w.pages.removeWidget(scroll)
        scroll.deleteLater()
    for page in new_pages:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(page)
        w.pages.addWidget(scroll)

    root = LiquidBackdrop()
    root.setObjectName('app')
    outer = QHBoxLayout(root)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)
    sidebar = QWidget()
    sidebar.setObjectName('sidebar')
    sidebar.setMinimumWidth(0)
    side = QVBoxLayout(sidebar)
    side.setContentsMargins(16, 25, 16, 18)
    side.setSpacing(12)
    brand = QHBoxLayout()
    mark = label('')
    mark.setPixmap(QPixmap(str(mark_path())).scaled(40, 40, Qt.KeepAspectRatio, Qt.SmoothTransformation))
    mark.setFixedSize(40, 40)
    mark.setAccessibleName('声域圆角矩形标识')
    brand.addWidget(mark)
    words = QVBoxLayout()
    words.setSpacing(2)
    words.addWidget(label(WORDMARK, 'brand'))
    words.addWidget(label(ENGLISH_WORDMARK, 'eyebrow'))
    brand.addLayout(words, 1)
    side.addLayout(brand)
    side.addWidget(label(SLOGAN, 'muted'))
    side.addSpacing(12)
    side.addWidget(label('创作空间', 'muted'))
    for index in (0, 1, 3, 2):
        side.addWidget(w.nav[index])
    side.addSpacing(8)
    side.addWidget(label('常用声线', 'muted'))
    w.favorites_box, w.favorites_layout = box(spacing=5)
    side.addWidget(w.favorites_box)
    side.addWidget(w.support_button)
    side.addWidget(w.support_group_label)
    side.addWidget(w.account_tier)
    side.addWidget(w.account_entry)
    side.addStretch(1)
    side.addWidget(w.client_version_label)
    side.addWidget(w.service_version_label)
    side.addWidget(button('收起到托盘', w.to_tray, 'quiet'))
    # Scroll the sidebar at large text sizes rather than compressing buttons.
    pane = QScrollArea()
    pane.setWidgetResizable(True)
    pane.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    pane.setWidget(sidebar)
    pane.setFixedWidth(216)
    w.sidebar_scroll = pane
    outer.addWidget(pane)

    content, content_body = box(spacing=16)
    content_body.setContentsMargins(24, 23, 24, 16)
    header = AdaptiveGrid([(680, 2)], spacing=13, stretches=[3, 2])
    heading, heading_body = box(spacing=6)
    w.page_title = label('', 'title')
    w.page_description = label('', 'muted', True)
    heading_body.addWidget(w.page_title)
    heading_body.addWidget(w.page_description)
    actions, actions_body = box()
    flow = FlowLayout(spacing=7)
    flow.addWidget(button('线路配置', lambda: w.show_page(0)))
    w.appearance_buttons = {}
    group = QButtonGroup(w)
    for mode, title in (('light', '浅色'), ('dark', '深色')):
        item = button(title, lambda checked=False, m=mode: set_appearance(w, mode=m), 'chip')
        item.setCheckable(True)
        group.addButton(item)
        w.appearance_buttons[mode] = item
        flow.addWidget(item)
    flow.addWidget(w.global_start_button)
    flow.addWidget(w.status_badge)
    actions_body.addLayout(flow)
    header.set_widgets([heading, actions])
    content_body.addWidget(header)
    content_body.addWidget(w.pages, 1)
    footer = QHBoxLayout()
    footer.addWidget(w.footer_label, 1)
    footer.addWidget(label('Ctrl + Alt + V 开始 / 停止 · Esc 停止', 'muted'))
    content_body.addLayout(footer)
    outer.addWidget(content, 1)
    w.setCentralWidget(root)
    w.global_stop_button.setParent(w)
    w.global_stop_button.hide()
    w.global_start_button.clicked.disconnect()
    w.global_start_button.clicked.connect(lambda: w.stop() if (
        w.running or w.loading or w.probing or w.route_checking or w.resource_dialog is not None) else w.toggle_start())
    w.liquid_surface = root
    w.client_version_label.setWordWrap(True)
    w.service_version_label.setWordWrap(True)
    w.page_animation = None
    w._liquid_selection = None
    apply_appearance(w)
    refresh_favorites(w)
    update_page(w, 0, animate=False)
    old_root.deleteLater()


def set_appearance(window, **changes):
    try:
        window.appearance_store.save(**changes)
    except (OSError, ValueError):
        window.show_notice('外观偏好未保存，请检查本机用户目录是否可写。')
        return
    apply_appearance(window)


def apply_appearance(window):
    w = window
    store = w.appearance_store
    w.setProperty('appearance', store.mode)
    w.setProperty('reducedMotion', store.reduced_motion)
    w.setProperty('reducedTransparency', store.reduced_transparency)
    if hasattr(w, 'web_studio'):
        from .web_studio import apply_studio_background
        apply_studio_background(w)
    else:
        w.setStyleSheet(stylesheet(store.mode))
    from .ui import navigation_icon
    from .appearance import PALETTES
    for index, item in enumerate(w.nav):
        item.setIcon(navigation_icon(index, PALETTES[store.mode]['accent']))
    for name, item in w.appearance_buttons.items():
        item.setChecked(name == store.mode)
    for control in w.findChildren(GlassCheckBox):
        if store.reduced_motion:
            control.animation.stop()
            control.set_position(float(control.isChecked()))
        control.update()
    if store.reduced_motion and w.page_animation:
        w.page_animation.stop()
        effect = w.pages.graphicsEffect()
        if effect:
            effect.setOpacity(1.)
    w.wave.setProperty('reducedMotion', store.reduced_motion)
    w.wave.set_level(w.wave.level, w.wave.running)
    w.liquid_surface.update()


def update_page(window, index, *, animate=True):
    w = window
    if not hasattr(w, 'liquid_surface'):
        return
    names = [('变声工作台', '保留声音细节，自然表达每一句。'),
             ('音色库', '喜欢的声线，随时找到。'),
             ('关于软件', '全部音色与功能直接可用。'),
             ('设备与设置', '按你的习惯，连接和表达。')]
    w.page_title.setText(names[index][0])
    w.page_description.setText(names[index][1])
    if animate and motion_enabled(w) and w.isVisible() and not hasattr(w, 'web_studio'):
        if w.page_animation:
            w.page_animation.stop()
        effect = w.pages.graphicsEffect()
        if effect is None:
            effect = QGraphicsOpacityEffect(w.pages)
            w.pages.setGraphicsEffect(effect)
        animation = QPropertyAnimation(effect, b'opacity', w)
        animation.setDuration(140)
        animation.setStartValue(.78)
        animation.setEndValue(1.)
        w.page_animation = animation
        animation.start()
    sync_surface(w)


def refresh_favorites(window):
    if not hasattr(window, 'favorites_layout'):
        return
    w = window
    button, _, _ = helpers()
    while w.favorites_layout.count():
        widget = w.favorites_layout.takeAt(0).widget()
        if widget:
            widget.hide()
            widget.deleteLater()
    models = [m for m in w.models if w.library_preferences.favorite(m.id)]
    if not models:
        models = [m for m in w.models if m.free]
    for model in models[:3]:
        item = button(model.name.split('-', 1)[-1], lambda checked=False, m=model: w.select_model(m), 'quiet')
        item.setToolTip(model.name)
        if model.avatar:
            item.setIcon(QIcon(str(app_root()/'data/avatars'/model.avatar)))
        w.favorites_layout.addWidget(item)


def sync_surface(window):
    if not hasattr(window, 'liquid_surface'):
        return
    w = window
    if w._liquid_selection != w.selected.id:
        w.library_detail_art.set_avatar(w.selected.avatar)
        w.library_detail_art.color, w.library_detail_art.symbol = w.selected.color, w.selected.symbol
        w.library_detail_name.setText(w.selected.name)
        w.library_detail_description.setText(w.selected.subtitle)
        w._liquid_selection = w.selected.id
    busy = w.running or w.loading or w.probing or w.route_checking or w.resource_dialog is not None
    w.global_start_button.setText(w.stop_button.text() if busy else w.start_button.text())
    w.global_start_button.setEnabled((busy and not w.stopping) or w.start_button.isEnabled())
    w.connection_summary.setText('实体麦克风\n'+w.mic.currentText()+'\n\n声域发送到\n'+
        (w.output_route.currentText() if w.audio_sink else w.output.currentText())+'\n\n'+w.virtual_hint.text())


def update_plans(window, configuration):
    """Open-source build: no paid plan reaches the UI, so there is nothing to price."""
    return
