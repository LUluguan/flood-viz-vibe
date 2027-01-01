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
- **欢迎页开机序列与侧栏分区（2027-01-01）**：`welcome.html` 本身是可用的静态导航页，`frontend/assets/welcome.js` 只做增强——纯函数层（`window.FLOODIntro`：逐字渐显、准星弧、两段飞行 `flightPlan`、音效、时间线）由 `tests/test_welcome_behavior.py` 在 node 沙箱里测，`boot()` 胶水只在页面带 `#introRoot` 时启动；「前往模拟」与 SKIP 必须保持 `<a href="index.html">`（无 JS 也能进地图页）。进入欢迎页有一句英文 TTS 女声播报（`createVoice` / `pickVoice`，语速 0.92、音调 0.9；中文句已按用户要求去掉）——浏览器禁止首次交互前出声，所以黑幕结束先试播，被拦（`onerror not-allowed` 或 600ms 没开口）就在黑幕上显示「点按任意处开始」（`#startBtn`），点一下再播并继续，8 秒不点静默继续；点「前往模拟」会 `voice.cancel()`。台词、音色挑选与闸门参数在 `welcome.js` 顶部常量里，由 `test_welcome_behavior.py` 守着。地球底图是离线 NaturalEarthII 打底、有 `FLOOD_KEYS.tdt` 才叠天地图（`.xml` 因此进了静态托管白名单）。地图页按功能分左右：左面板 `#panel`（`.map-panel`，窄屏底部抽屉）是操作侧「情景 → 分析」，右面板 `#rpanel`（页头 `data-fold` 可收起，窄屏右上角下拉）是查看侧「结果 → 图层」；段用 `data-sec` 标，开关按钮用 `.btn.tgl` + `aria-pressed`，折叠用 `data-fold`（`FLOOD.initFolds`，带 `data-label-open/closed` 时文字随状态切换）；相关守卫在 `test_frontend_quality.py` 末尾
- **三个场景各自独立成页（2027-01-01）**：`index.html` 只做珠江新城重现期模拟（不再有模式切换；支持 `?t=<重现期>` 与 `?feat=evac` 直达）；在线模拟是独立页 `frontend/pages/online.html`（从主页复制裁剪而来，带同样的三维场景 / 左右面板 / 实时雨情 / 智能问答，进页面默认跑 100mm，支持 `?rain_mm=` 直达）；真实事件用已有的 `realevent.html`。两页页头下方互设入口。**`index.html` 与 `online.html` 的场景代码（建筑 / 水体 / 分区 / 易涝点 / 演进 / 雨情 / 问答 / 过程线）是复制关系，改一处要同步另一处**；两页的智能问答动作跨页直达。新增页面必须同时登记 `app._PAGE_NAMES` 与 `tests/test_local_resources.py` 的 `PAGES`（12 页），否则文件在磁盘上却 404——`test_every_page_is_served_by_the_app` 守着
