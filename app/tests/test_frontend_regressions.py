"""前端异步契约与后台任务终态可见性的回归测试。"""
from __future__ import annotations

import uuid
from pathlib import Path


INDEX = Path(__file__).resolve().parents[1] / "web" / "index.html"
GUIDE = Path(__file__).resolve().parents[1] / "web" / "guide.html"
MCP_SERVER = Path(__file__).resolve().parents[1] / "mcp_server.py"


def _index_source() -> str:
    return INDEX.read_text(encoding="utf-8")


def test_search_responses_are_guarded_by_request_and_navigation_generations():
    source = _index_source()

    assert "AIQ_SEQ=0" in source
    assert "seq!==AIQ_SEQ||navSeq!==NAVSEQ||ctrl.signal.aborted" in source
    assert "seq===AIQ_SEQ&&AIQ_CTRL===ctrl" in source
    assert "seq!==SEARCH_SEQ||navSeq!==NAVSEQ||ctrl.signal.aborted" in source
    assert "seq===SEARCH_SEQ&&SEARCH_CTRL===ctrl" in source
    assert "if(FS_CTRL){FS_CTRL.abort();FS_CTRL=null;}invalidateAIRequest(true);invalidateSearchRequest();stopCardOriginalPreview();selectionPaintCancel()" in source


def test_search_scope_is_visible_and_ai_search_never_inherits_or_exports():
    source = _index_source()

    assert 'id="searchScopeButtons"' in source
    assert 'id="searchClearBtn"' in source
    assert "function searchScopePayload()" in source
    assert "function clearTopSearch()" in source
    assert "function resetSearchStateForBrowse()" in source
    assert "FACETS={};SEARCH_SCOPE=searchScopePayload()" in source
    assert "范围：${attr(searchScopeLabel())}" in source
    assert 'id="aiFollow"' not in source
    assert "base_tag_ids" not in source
    assert "/api/ai_export" not in source
    assert "aiExportConfirm" not in source


def test_text_and_ai_results_share_a_real_backend_media_filter():
    source = _index_source()

    assert "SEARCH_MEDIA='all'" in source
    assert "function searchMediaSwitch()" in source
    assert "function setSearchMedia(media)" in source
    assert "media:SEARCH_MEDIA" in source
    assert 'aria-label="搜索结果素材类型"' in source


def test_mcp_export_requires_explicit_confirmed_asset_ids():
    source = MCP_SERVER.read_text(encoding="utf-8")
    assert '"/api/ai_export"' not in source
    assert "请先调用 miying_search(query) 获取并确认素材 ID" in source
    assert "请提供明确的 asset_ids" in source


def test_export_copy_wording_describes_registered_main_file_semantics():
    source = _index_source()

    assert "复制每条素材的主文件" in source
    assert "RAW+JPG 配对只复制 JPG" in source
    assert "延时序列只复制登记的代表帧" in source
    assert '<option value="original">复制原素材</option>' not in source


def test_download_toolbar_is_explicitly_4k_jpg_and_export_defaults_are_compact():
    source = _index_source()

    assert "action('加入项目','openProjectPicker()'" in source
    assert "b('加入项目篮','openProjectPicker()'" not in source
    assert "{to:'desktop',preset:'jpg4k'}" in source
    assert "'/download?preset=jpg4k'" in source
    assert "{targets:picked,to:'desktop',preset:'jpg4k'}" in source
    assert "{targets:picked,preset:'jpg4k'}" in source

    assert 'id="exportType" value="image"' in source
    assert 'id="imgRes" value="jpg4k"' in source
    assert 'data-export-type="image" aria-pressed="true"' in source
    assert 'data-image-preset="jpg4k" aria-pressed="true"' in source
    assert 'class="export-mode-grid"' in source
    assert 'class="export-preset-grid"' in source
    assert '4K JPG（全部转 JPG；超过 4K 缩到 4K' not in source


def test_export_drawer_snapshots_targets_and_guards_async_actions():
    source = _index_source()

    assert "EXPORT_TARGETS=picked.map(t=>({...t}))" in source
    assert "targets:EXPORT_TARGETS" in source
    assert "if(EXPORT_BUSY)return" in source
    assert "const seq=DETAIL_SEQ,r=await jget('/api/dialog/export_folder')" in source
    assert "if(seq!==DETAIL_SEQ)return" in source


def test_video_opening_uses_original_directly_without_proxy_generation():
    source = _index_source()

    assert "v.src='/api/asset/'+aid+'/media'" in source
    assert "v.src='/api/asset/'+a.asset_id+'/media'" in source
    assert "首次播放正在生成流畅预览" not in source
    assert "watchOriginalStall" not in source
    assert "playbackPlan(" not in source
    assert "playback_media" not in source


def test_missing_detail_cover_and_play_button_use_independent_centered_layers():
    source = _index_source()

    assert '<div class="heroy" id="heroBox">${cardPreviewHTML(a,' in source
    assert ".heroy.missing-cover .noimg-content{position:absolute;inset:0;z-index:1" in source
    assert ".heroplay{z-index:5}" in (INDEX.parent / "workspace-ui.css").read_text()


def test_folder_type_switch_and_card_scrub_use_restored_frames_without_persistent_generation():
    source = _index_source()

    assert "FS_MEDIA='all'" in source
    assert 'aria-label="素材类型筛选"' in source
    assert "['all','image','video'].includes(media)" in source
    assert source.count("media:FS_MEDIA") >= 2

    start = source.index("const CARD_SCRUB=")
    end = source.index("function assetCard", start)
    scrub = source[start:end]
    assert "let CARD_SCRUB_ENABLED=true" in source
    assert "if(!CARD_SCRUB_ENABLED||!cardScrubFinePointer()" in scrub
    assert "s.video=document.createElement('video')" in scrub
    assert "apply_lut" not in scrub
    assert "/preview?" not in scrub
    assert "v.currentTime=t" in scrub
    assert "s.video.removeAttribute('src');s.video.load();s.video.remove()" in scrub
    assert "/frame_at" not in scrub
    assert "/skim" not in scrub
    assert ".play(" not in scrub
    assert 'id="cardScrubCk"' in source
    assert "function saveCardScrub(el)" in source
    assert "'card_scrub_enabled'" in source
    assert "CARD_SCRUB_ENABLED=h.card_scrub_enabled!==false" in source
    assert "const CARD_IMAGE_KINDS=new Set(['photo','raw','timelapse'])" in source
    assert "img.src='/api/asset/'+s.aid+'/media'" in source
    assert "function stopCardOriginalPreview()" in source
    assert 'data-preview-id="${attr(a.asset_id)}"' in source
    assert "不套 LUT，不保存扫视画面" in source


def test_browse_mode_and_palette_switches_preserve_the_existing_action_contract():
    source = _index_source()

    assert "const UI_LAYOUTS=['desk','cinema']" in source
    assert "const UI_THEMES=['noir','ocean','violet','forest','cloud']" in source
    assert "dataset.uiLayout=['desk','cinema'].includes(l)?l:'desk'" in source
    assert "data-ui-layout=\"cinema\"" in source
    assert "data-ui-layout=\"catalog\"" not in source
    assert "data-ui-theme=\"noir\"" in source
    assert "data-ui-theme=\"cloud\"" in source
    assert "function applyUiPreferences(" in source
    assert "function toggleBrowseMode()" in source
    assert "queueUiSave({ui_layout:wanted})" in source
    assert "queueUiSave({ui_theme:wanted})" in source
    assert "applyServerUiPreferences(h,BOOT_THEME_VERSION)" in source
    assert 'id="browseModeBtn"' in source
    assert 'id="catalogPanel"' not in source
    assert "function renderCatalogPanel()" not in source
    assert "五套配色只改变颜色" in source
    assert ">快扫文件夹</button>" in source
    assert ">打标</button>" in source
    assert ">扫描</button>" not in source
    assert "actThumbs()" not in source
    assert "actFine()" not in source
    assert "正在读取原片画面" in source
    assert "已有预览图立即显示" in source
    assert "没有小图仍可浏览与打标" in source
    assert "使用当前模型重新打标已有结果" in source
    assert "op:'organize'" in source
    assert "card-hover-actions" not in source
    assert "const SETTINGS_TABS=[" in source
    assert "['projects','项目与导出','收集、排序、备注与输出']" in source
    assert "['about','帮助与关于','说明、快捷键、版本与作者']" in source
    assert "function switchSettingsTab(id)" in source
    assert 'data-settings-tab="${id}"' in source
    assert 'data-settings-panel="${id}"' in source
    assert "关于觅影与使用说明</button>" not in source


def test_brand_home_project_cards_and_original_preview_share_clear_click_contracts():
    source = _index_source()
    projects = (INDEX.parent / "projects.js").read_text(encoding="utf-8")

    assert 'class="brand-home" onclick="openFS(\'\')"' in source
    assert 'class="brand-logo-link" href="https://www.yeehx.com"' in source
    assert '<span class="brand-name">觅影</span>' in source
    assert '<span class="brand-library">素材库</span>' in source
    assert 'id="appVersion" onclick="openAbout()"' in source
    assert "document.querySelector('.brand small')" not in source

    assert "const lbList=()=>shownA.filter(a=>a&&a.asset_id)" in source
    assert 'src="/api/asset/${a.asset_id}/media"' in source
    assert "function lbImageFail(img)" in source
    assert "function detailHeroHTML(d)" in source
    assert "const a={...d,width:d.facts?.width,height:d.facts?.height}" in source
    assert "${cardPreviewHTML(a," in source

    assert 'class="project-grid"' in projects
    assert 'class="project-card"' in projects
    assert "cardPreviewHTML(x," in projects
    assert "onclick=\"openLightboxById('${esc(x.asset_id)}')\"" in projects
    assert "openAsset('${esc(x.asset_id)}')" in projects
    assert "projectDragStart(event" in projects
    assert "/reorder" in projects
    assert "projectMove(" not in projects
    assert "openAssetMore(" in projects
    assert "locateAssetInLibrary(" in (INDEX.parent / "workspace-refinement.js").read_text()
    assert "projectLocateAsset(" not in projects
    assert "function locateAssetInLibrary(" in source
    assert "await openFS(d.folder_path)" in source
    assert "FS_MEDIA='all'" in source
    assert "selA.add(aid)" in source
    assert "scrollIntoView({behavior:'smooth'" in source


def test_cards_support_hold_and_drag_selection_featured_location_and_cloud_contrast():
    source = _index_source()

    assert 'onpointerdown="selectionPaintDown(event,' in source
    assert 'onclick="toggleA(' not in source
    assert "function selectionPaintDown(" in source
    assert "setTimeout(selectionPaintStart,200)" in source
    assert "document.elementFromPoint(" in source
    assert "selectionPaintApply(cell.dataset.id)" in source
    assert "s.add?selA.add(id):selA.delete(id)" in source
    assert "if(active)renderBar();else toggleA(anchor,{shiftKey})" in source
    assert "const locateAction=" not in source
    assert "assetQuickActions(a.asset_id)" in source
    assert "openAssetMore(event," in (INDEX.parent / "workspace-refinement.js").read_text()
    assert "VIEW==='search'" in source
    assert "locateAssetInLibrary(aid)" in (INDEX.parent / "workspace-refinement.js").read_text()
    assert "compact-card-meta" in source
    assert "['default','相关度']" in source
    assert "window.__MIYING_READY=true" in source
    assert 'html[data-ui-theme="cloud"] .cell .noimg' in source
    assert 'html[data-ui-theme="cloud"] .project-card-media.missing' in source
    assert "#lightbox .vbtn" in source


def test_agent_tools_cannot_bypass_hidden_folders_with_stale_asset_ids():
    source = MCP_SERVER.read_text(encoding="utf-8")

    assert "def _agent_asset(asset_id: str) -> dict:" in source
    assert 'if a.get("hidden"):' in source
    assert "智能体不可查找或读取" in source
    # preview / original / explicit export / reveal must all resolve through the guard.
    assert source.count("_agent_asset(aid)") >= 4


def test_reveal_wording_is_cross_platform_and_available_in_lightbox():
    source = _index_source()

    assert source.count("在访达中显示") >= 2
    assert "onclick=\"revealAsset('${a.asset_id}')\">在访达中显示" in source
    assert "在 ${FM} 显示" not in source
    assert "已在访达中选中原文件" in source


def test_capture_metadata_is_visible_in_detail_and_lightbox():
    source = _index_source()

    assert "function captureDetailHTML(facts)" in source
    assert "${captureDetailHTML(d.facts)}" in source
    assert "相对起飞点高度" in source
    assert "SRT 绝对高度" in source
    assert "GPS 海拔" in source
    assert "d_log:'D-Log'" in source
    assert "d_log_m:'D-Log M'" in source
    assert "具体类型待确认" not in source
    assert 'id="lbCapture"' in source
    assert "lbLoadCapture(a,detailPromise);" in source
    assert "lbVideoInit(a,detailPromise);" in source
    assert "captureCompactText(d.facts)" in source
    assert "精确 GPS 只显示在素材详情中，不写入标签或描述" in source


def test_embedding_uses_saved_connection_manager_instead_of_free_form_model_fields():
    source = _index_source()
    manager = (Path(__file__).resolve().parents[1] / 'web/ai-connections.js').read_text()
    assert 'id="embedding-key"' not in source
    assert 'id="embedding-model"' not in source
    assert 'id="aiConnectionsSettings"' in source
    assert "embedding:'含义相似搜索'" in manager
    assert 'data-route="choice"' in manager
    assert '<optgroup label=' in manager
    assert '<input data-route="model"' not in manager
    assert '<option value="">未配置</option>' in manager
    assert "本地失败不会自动转在线" in manager
    assert "/api/semantic/enable" in source
    assert 'id="semanticEnabled"' in source
    assert "自动补齐本机含义索引" in source
    assert "含义相似搜索（可选增强）" in source
    assert "给搜索补上“意思接近”的匹配" in source
    assert "不是第三个搜索框" not in source


def test_first_screen_recovers_without_reopening_the_app():
    source = _index_source()

    assert "async function startupRetry" in source
    assert "async function retryStartupView" in source
    assert "重新载入素材库" in source
    assert "你不需要关闭觅影" in source
    assert "document.body.dataset.ready='1';window.__MIYING_READY=true;" in source
    assert "const opened=await openFS('',true);" in source
    assert "if(opened===false)showStartupRecovery();" in source


def test_missing_original_uses_explicit_stale_record_message():
    source = _index_source()

    assert "function sourceStateHTML(d)" in source
    assert "失效素材记录" in source
    assert "请检查文件位置" in source
    assert "function lbShowSourceUnavailable" in source


def test_rating_hover_is_cumulative_in_detail_toolbar_and_lightbox():
    source = _index_source()

    assert "function previewRating(wrap,n)" in source
    assert "i<n" in source
    assert 'onpointerleave="clearRatingPreview(this)"' in source
    assert "rating-preview-on" in source
    assert 'onpointerenter="previewRating(this.parentElement,${n})"' in source


def test_guide_explains_indexing_agent_privacy_and_red_requirements():
    guide = GUIDE.read_text(encoding="utf-8")

    assert "让人和 Agent 都能一句话找到镜头" in guide
    assert "快扫给整块盘画地图" in guide
    assert "少量素材可以不快扫，直接打标" in guide
    assert "每个含素材的文件夹挑少量代表素材" in guide
    assert "不会发送给玩椰或 YEEHX" in guide
    assert "REDCINE-X PRO" in guide and "REDline" in guide
    assert "完整 <code>.RDC</code> 文件夹" in guide
    assert "Sony：DCIM 与完整 M4ROOT" in guide
    assert "Nikon：NEF、MOV/MP4 与 N‑RAW 母版" in guide
    assert "Panasonic：PRIVATE / PANA_GRP / CONTENTS 不拆散" in guide
    assert "Canon：DCIM、XFVC 与 CRM 目录" in guide
    assert "<code>.NEV</code> 和 <code>.CRM</code> 目前应归档保存" in guide
    assert "Nikon N‑Log、Panasonic V‑Log、Canon Log 请手动选 LUT" in guide
    assert "成为带类目前缀的 Keywords" in guide
    assert "AI 描述、素材备注、项目内备注、项目总说明和星级" in guide
    assert "不会替你创建剪辑时间线" in guide
    assert guide.rfind("谁是玩椰，为什么做觅影并开放源代码") > guide.rfind(
        "项目篮导入 Final Cut 后，标签和备注在哪里"
    )
    assert "搜索“武当山”为什么出现很多武汉素材" not in guide


def test_single_search_box_has_explicit_ai_mode_and_bounded_fallback():
    source = _index_source()

    assert source.count('id="q"') == 1
    assert 'id="aiq"' not in source
    assert 'id="searchModeBtn"' in source
    assert "function toggleSearchMode()" in source
    assert "function submitTopSearch()" in source
    assert "SEARCH_MODE==='ai'" in source
    assert "AI 搜索超时，已自动改用快速关键词搜索" in source
    assert "},16000)" in source


def test_persistent_settings_use_confirmed_server_state_and_custom_switches():
    source = _index_source()

    assert "function saveAppToggle(el,key,onText,offText,rerender=false)" in source
    assert "const actual=!!APP_SETTINGS[key];el.checked=actual" in source
    assert "lightbox_sound_enabled" in source
    assert "startup_welcome_enabled" in source
    assert "semantic_search_enabled" in source
    assert "appearance:none" in source


def test_folder_picker_cancel_does_not_open_the_manual_fallback_and_video_defaults_to_sound():
    source = _index_source()

    assert "e.status=r.status" in source
    assert "if(e&&e.status===409)return" in source
    assert "if(e&&e.status===501)return openDrawer('手动选择文件夹'" in source
    assert source.count("PREF.get('muted','0')") >= 4
    assert "PREF.get('muted','1')" not in source
    # 卡片扫视复用静音原片播放器，绝不逐次请求抽帧。
    scrub = source[source.index("function cardScrubStart("):source.index("function cardImageAttrs(")]
    assert "document.createElement('video')" in scrub
    assert "v.muted=true" in scrub
    assert "fetch(" not in scrub


def test_task_snapshot_keeps_recent_error_until_it_is_persistently_dismissed():
    from app import db
    from app.tasks import manager

    db.init_db()
    tid = f"task_frontend_{uuid.uuid4().hex}"
    now = db.now()

    def _insert(conn):
        conn.execute(
            "INSERT INTO tasks(task_id,queue,kind,title,total,done,failed,status,error,created_at,updated_at) "
            "VALUES (?, 'export', 'frontend_contract', '导出回归', 2, 1, 1, 'partial', NULL, ?, ?)",
            (tid, now, now),
        )
        conn.execute(
            "INSERT INTO task_items(task_id,item_key,status,error) VALUES (?, 'missing.mov', 'failed', ?)",
            (tid, "原文件已离线"),
        )

    db.write(_insert)
    try:
        snap = manager.snapshot()
        result = next(row for row in snap["recent"] if row["task_id"] == tid)
        assert result["status"] == "partial"
        assert result["done"] == 1 and result["failed"] == 1
        assert result["errors"] == ["原文件已离线"]
        assert all(row["task_id"] != tid for row in snap["tasks"])

        from app.main import api_task_action, api_tasks

        public = api_tasks()
        assert next(row for row in public["recent"] if row["task_id"] == tid)["errors"] == [
            "原文件已离线"
        ]

        assert api_task_action(tid, "dismiss") == {"ok": True}
        assert all(row["task_id"] != tid for row in manager.snapshot()["recent"])
        saved = db.connect().execute(
            "SELECT status FROM tasks WHERE task_id=?", (tid,),
        ).fetchone()
        assert saved["status"] == "dismissed"
        assert db.connect().execute(
            "SELECT error FROM task_items WHERE task_id=?", (tid,),
        ).fetchone()["error"] == "原文件已离线"
        assert manager.dismiss_task_result(tid) is False
    finally:
        def _cleanup(conn):
            conn.execute("DELETE FROM task_items WHERE task_id=?", (tid,))
            conn.execute("DELETE FROM tasks WHERE task_id=?", (tid,))

        db.write(_cleanup)


def test_task_result_close_button_uses_persistent_backend_action():
    source = _index_source()

    assert "await jpost('/api/task/'+id+'/dismiss')" in source
    assert "关闭这条提示；任务历史仍保留" in source
    assert "TASK_DISMISSED" not in source


def test_runtime_port_helper_tracks_launcher_environment(monkeypatch):
    from app import main

    monkeypatch.setenv("YEEHX_PORT", "9012")
    assert main._configured_port() == 9012
    monkeypatch.setenv("YEEHX_PORT", "not-a-port")
    assert main._configured_port() == 8788
