# 安全策略

## 范围

本项目维护一条 CI 流水线：从公开上游下载规则，清洗合并后发布 `.txt` / `.mrs`。

在范围内：

- `scripts/`、`.github/`、`sources.urls`、`config.yaml`
- 产物生成逻辑、路径约束、清单一致性和发布前校验

不在范围内：

- `MetaCubeX/mihomo` 内核本身
- 上游规则列表的内容准确性或是否被投毒
- 代理客户端行为
- 使用产物造成的直接或间接后果

## 信任模型

- 流水线会下载并执行 mihomo 内核，仅用于把 `.txt` 编译成 `.mrs`。内核按架构选择
  amd64 或 arm64，校验 GitHub asset digest、解压后 SHA-256、ELF 架构和可运行性。
- `kernel-bump.yml` 验证新版本及两个架构哈希后，把更新提交到固定的 `automation/mihomo-kernel`
  分支并创建 PR，经同一 CI run 的必需检查、CodeQL 分析和文件白名单核验后，由机器人按精确 HEAD
  调用 GitHub 服务端合并 API，不再直接推送，也不让异步授权继承到后续提交。
  如果不接受该模型，请禁用该 workflow 的 commit job。
- 同一 tag 下只允许自动补全空哈希；已有非空哈希与上游资产不一致时，自动升级会失败并告警，
  不会直接改写信任锚，必须人工核查后处理。
- 上游规则是不可信文本，不会被当作代码执行，但内容会原样进入发布产物。
- Dependabot PR 由私有 `ruleset-deps-merger` GitHub App 的安装令牌登记 GitHub 原生 auto-merge；
  仅允许配置中的分组在精确 HEAD SHA 和同一 CI run 的全部必需检查通过后登记，最终合并仍受 `main`
  服务端 ruleset 约束。发布状态与内核 PR 的文件白名单基于捕获的 base/head 提交比较（包括重命名源
  路径）。内部 PR 先撤销并回读确认本 App 的旧授权，再按精确 HEAD 调用服务端合并 API；Dependabot
  登记后由 GitHub 异步完成合并。不运行定时补扫或轮询。过期事件、未决状态和核验异常不修改当前授权；
  当前 HEAD 的策略拒绝及内部 PR 的旧授权迁移才撤销并回读确认，不接管其他来源。Bot 不执行 PR 分支代码，
  不具有 ruleset bypass 或 Administration 权限；私钥只保存在仓库 Secret 中，可暂停 installation 回滚。
- 第三方 GitHub Actions 均按 commit SHA 固定。

## 报告漏洞

请优先通过 GitHub Security 的 **Report a vulnerability** 私密入口提交。
如果该入口不可用，请创建不含利用细节的 Issue 请求私下沟通。

报告请包含受影响的 commit 或 Release、复现步骤和影响面。我们确认后会协调修复与披露。

## 不在范围内

- 上游规则的误报、漏报或内容变更
- mihomo 内核漏洞与崩溃
- 通用网络攻击、第三方镜像或代理服务问题
- 由使用本仓库产物产生的后果
