# AGENTS.md — 给 AI 编码助手的仓库说明

本仓库是单账号、真机、手动付款的大麦/猫眼辅助买票工具。AI 助手在本仓库
工作时遵守以下约定（与 README 合规红线一致，冲突时以红线为准）。

## 红线（不可突破）
- 不做验证码代解、签名逆向、接口直调、代理池、批量注册、自动支付、多账号。
- 提交点击只发一次；提交后默认只读观察不代点「继续尝试」，仅 --auto-continue-max 显式开启时有界自动点（每次点后观察，成功/售罄/验证即停）。
- 验证/滑块出现即停交人工；付款永远人工。
- 观演人等敏感信息只在 config.local.jsonc（gitignored），不写入代码/日志/提交。

## 工作方式（证据驱动迭代）
1. 先读代码 + docs/research/ 最新实战日志/复盘，再提改动；把链路拆成
   分段时间（CTA/面板/订单/提交）定位卡点，不凭感觉优化。
2. 改动分轮、每轮回答一个问题；交付一个累计 patch（注明基线），
   在干净基线上验证 apply + `python3 -m unittest discover -s tests` 全过。
3. 已实战验证或失败可安全回退的才默认开；定时/投机类
   （--cta-lead-ms、--speculative-confirm-ms）保持 opt-in 默认关，
   演练确认前不建议上实战。实测负收益的实验（order-depth、
   result-observation）不要再启用。
4. 每场实战日志归档 docs/research/ 并写复盘：时间线、判定、待查项；
   合并保留证据链不 squash，合并点打 tag。
5. 用户自己跑真机命令贴输出时，给一条可复制命令并说明回贴什么，
   不要假设能直接操作用户的手机/Mac。

## 常用命令
- 测试：`python3 -m unittest discover -s tests`
- 演练（不提交）：`.venv/bin/python scripts/rush.py --show-tag <tag> --expected-total <金额>`
- 基准（只读）：`.venv/bin/python scripts/benchmark_hot_path.py --runs 20`
