# 工作约定（C2132 参赛项目）

## Git 推送必须经用户确认
- **任何 `git push`（以及 `git commit`）之前，必须先向用户说明要提交/推送的内容，得到用户明确同意后才能执行。**
- 用户未要求时，所有改动只保留在工作区，不得自行提交或推送。
- 例外：无。即使用户说"推 git"时，也应先列出待推送清单供确认（如与上次推送内容一致可简要说明后直接推）。

## 项目背景速览
- 华南农业大学 2026 易智瑞杯中国大学生 GIS 竞赛 C2132 作品《洪涝可视化（vibe）——三维城市降雨洪涝可视化表达》（2026-10-25 由用户要求更名，原名《基于 WebGIS 的三维城市降雨洪涝可视化表达》）
- 技术栈：FastAPI（app.py，8001 端口）+ CesiumJS 三维 + ECharts 大屏 + PostGIS（可选）+ UNet 深度学习
- 远程仓库：github.com/LUluguan/flood-viz-vibe（main 分支；2026-10-25 由 WebGIS 更名而来，旧链接自动重定向）
- 竞品调研：19 个应用开发组获奖作品的功能清单与缺失功能分析（2026-08-29 完成调研；笔记原存 `.tmp_read/rival_works_notes.md`，已随 2026-10-26 临时文件清理移除，结论已吸收进当时的功能实现）
- 代码布局（2026-12 分层）：后端在 `backend/floodviz/`（`app.py` 路由层 + `core/` `domain/` `storage/` `ml/` 子包）；根 `app.py` 仅是兼容入口（`uvicorn app:app` 与 `import app` 不变，测试里 `monkeypatch.setattr(app, ...)` 作用于真实模块）；前端在 `frontend/`（`pages/` 页面，URL 仍是 `/index.html` 等；`assets/` 资源与生成数据）
- **数据源接缝约定**：`_get_dtm` / `_get_flood_model` / `_load_depth_tif` / `_get_buildings` / `_get_pop` 定义在 `backend/floodviz/domain/terrain.py`（各模块以 `flood_terrain` 别名导入），其它模块一律写 `flood_terrain.xxx()` 调用。测试里替换数据源必须 `monkeypatch.setattr(flood_terrain, ...)`；打在 `app` 上只改兼容门面、不会影响调用方（`tests/test_module_split.py` 有守卫会直接报错）
- **前端约定（2026-12 优化后）**：每页都引入 `/frontend/assets/common.css`（设计令牌 `--primary` / `--text-3` / `--accent`、焦点样式、`.map-panel` 窄屏底部抽屉）和 `common.js`。可点击控件一律用 `<button type="button">`（保留原 class），不用 div/span 加 onclick，也不写内联事件属性；提示用 `FLOOD.toast()`，不用 `alert`；图标用 `<i data-ico="名称">` / `FLOOD.icon()`，不用 emoji；字号不小于 12px；表单控件必须有 `for` / `aria-label` 关联标签。地图页侧栏挂 `.map-panel`、地图容器挂 `.map-host`。三维水体必须经 `FLOOD.addBaseWater` 构建（高度必须是常量：高度属性非恒定会让 Cesium 每帧在主线程重建几何，主页曾因此只有约 4fps）。以上约定由 `tests/test_frontend_quality.py`（静态守卫）和 `tests/test_frontend_behavior.py`（node 行为测试）守住，改页面前先看这两个文件
