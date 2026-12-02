# pairwise-share-card-render

## 领域

应用开发

## 主题

分享卡片合成与资源就绪

## 问题（六个症状）

1. 分享图按**固定画布尺寸**合成，长标题不换行、直接溢出画布。
2. 头像**异步加载**，合成时还没回来，导出后头像是空白。
3. 分享到不同平台按**同一尺寸**输出，竖版平台（小红书 / 抖音 / Story）上下被裁。
4. 合成在后台线程进行，用户连续点击分享生成多张，**回调顺序错乱**。
5. 分享面板**取消后仍上报成功**。
6. 结果与回调归属不清：旧请求的结果可能投递到新请求的回调。

## 修复对应关系

| 入口 / 模块 | 修复点 |
| --- | --- |
| `shr_text_wrap` → `mobile/_text.py` | 文本按折行布局：显式换行保留、CJK 逐字断行、拉丁文按词断行、避头尾（kinsoku）、实测字宽、字号阶梯收缩、行数预算内末行省略号；任何行宽不超过内容宽度 |
| `shr_asset_ready` → `mobile/_assets.py` | 资源按就绪等待：`AssetTicket` 状态机（pending/loading→ready/failed/timed_out/cancelled/stale）与 `AssetLedger` 轮询门；未就绪绝不报 ready，超时落 `timed_out`；失败/超时走显式首字母占位，不导出空白头像 |
| `shr_platform_spec` → `mobile/_platform.py` | 尺寸按平台规格：内置 14 个平台画布（小红书/朋友圈 1080×1440、抖音/Instagram Story 1080×1920、Twitter 1600×900、Facebook 1200×630、方形 1080×1080 等），含安全区、字号预算、别名归一；`fit_into_platform` 给出 contain 零裁剪 / cover 裁剪量 |
| `shr_serial_dedup` → `mobile/_queue.py` | 任务按串行去重：`SerialDedupQueue` 单 worker FIFO；同 key 运行/排队任务合并到同一个 `SharedFuture`（coalesce），`replace=True` 时排队旧任务被新请求取代（last wins）；每个任务带单调 sequence |
| `shr_callback_owner` → `mobile/_callback.py` | 结果按回调归属：`CallbackDispatcher` 以 `(owner, slot)` + generation 绑定请求；同槽位旧代迟到结果判 `stale` 丢弃，已取消判 `cancelled`，重复投递判 `duplicate`；无 slot 的独立平台请求乱序完成也各自投递 |
| `shr_report_truth` → `mobile/_callback.py` | 上报按真实结果：`ShareReporter` 把 `panel_dismissed` 映射为 cancelled、`platform_returned` 仅在 payload 显式 success/completed 时记成功；取消后的 `claim_success` 被 suppressed；`truth_report` 校验 reported_success == actual_success |

九个生命周期入口（`load_sharecard` / `build_sharecard` / `render_sharecard` /
`validate_sharecard` / `metrics_sharecard` / `audit_sharecard` /
`fallback_sharecard` / `determinism_sharecard` / `replay_sharecard`）把上述
机制串成流水线：

```
load（任意输入 → 规范卡片）
  → build（平台规格 + 折行布局 + 资产台账 → 可回放 plan）
  → render（资产门等待 → 软件光栅合成 → 编码 PNG）
  → validate / metrics / audit（几何、安全区、对比度、资产、尺寸、上报一致性）
  → fallback（任何垃圾输入都产出带 PNG 的合法卡片）
  → determinism / replay（同输入字节一致；按 plan 逐字节复绘）
```

## 目录

- `mobile/sharecard.py`：15 个对外入口（六个 `shr_*` 修复入口 + 九个生命周期入口）
- `mobile/_text.py`：分词、折行、避头尾、字号收缩与省略号
- `mobile/_raster.py`：纯标准库 RGBA 画布、形状/渐变/合成、PNG 编解码、文本度量与
  光栅化（安装 Pillow 时仅用于字形绘制与 PNG 快速编码，无 Pillow 时使用确定性
  内置字形回退，布局与断言同样成立）
- `mobile/_assets.py`：异步资产票据、台账、就绪门、解码与占位
- `mobile/_platform.py`：平台规格表、别名、安全区与 contain/cover 几何
- `mobile/_queue.py`：串行去重队列与共享 Future
- `mobile/_callback.py`：回调归属分发器与真实结果上报器
- `mobile/_compose.py`：加载、构建计划、合成渲染
- `mobile/_verify.py`：校验、度量、审计、兜底、确定性与回放
- `tests/test_sharecard.py`：仓库自带 15 个参数化契约用例（`fn(1)` 非 None）
- `tests/test_sharecard_behavior.py`：六修复的行为级用例 + 回归用例（62 项）
- `verify_behaviors.py`：不依赖 pytest 的端到端行为自检（70 项检查）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q          # 契约 15 例 + 行为/回归 47 例，共 62 passed
python3 verify_behaviors.py   # 独立行为自检，末尾打印 ALL PASS，退出码 0
python3 -I verify_behaviors.py  # 隔离模式（禁用用户 site-packages）同样 ALL PASS
```

初始状态：`mobile/sharecard.py` 的 15 个函数全部抛出 `NotImplementedError`，
15 个契约用例全部失败；实现后上述命令全部通过。
