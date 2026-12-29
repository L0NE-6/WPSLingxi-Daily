# Changelog

## v1.2.0 - 2026-12-29

- 新增体验版每月免费权益（`/api/public/v1/privileges/monthly`，每月 800 智点，独立于成长计划）：
  - `POST /status` 查询 `status` / `reward_amount` / `granted_amount` / `captcha`；
  - `status=auto_claim` 时 `POST /auto_claim` 自动领取；
  - `status=manual_claim` 需极验滑块：可用 `WPSLINGXI_MONTHLY_CAPTCHA` 传入 `getValidate()` 四字段 JSON，脚本代为 `POST /claim`；
  - 非体验版账号 403 `PermissionDenied` 记为「不适用」，网络/协议异常只记说明，不影响每日签到结论；
  - 领取结果并入 `credit` / `message` / `detail.monthly_privilege`。
- 新增离线测试：验证码 JSON 解析、手动/自动领取、403 不适用、401 鉴权失败、网络异常降级。

## v1.1.0 - 2026-12-18

- Added 灵犀成长计划 `GET /api/public/v1/growth_plan`：`login_reward` / `tasks` claimable 领取、`daily_expert_mode` 专家模式对话、`milestones` 连续活跃里程碑（带 `period_key` 领取）。
- 与 magpie `wps-lingxi` v1.2.0 对齐。

## v1.0.1 - 2026-11-26

- Added optional CookieCloud account loading with `PyCookieCloud==1.0.4`.
- Added single-profile and multi-profile environment variables with static-cookie priority and `wps_sid` deduplication.
- Added same-domain `wps_sid`/`uid` pairing, per-profile failure isolation, a 30-second fetch limit, recursive JSONL redaction, safe push-error logging, and Python 3.8/3.11 CI coverage.

## v1.0.0 - 2026-11-24

- Added multi-account WPS Lingxi check-in.
- Added `daily_check_in` task extraction, date selection, claim, and strict task/balance readback.
- Added primary/fallback domain handling, JSONL results, GitHub Actions, offline tests, and six-language docs.
