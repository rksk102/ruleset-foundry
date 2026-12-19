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

- 流水线使用 Linux AMD64 版 mihomo 把 `.txt` 编译成 `.mrs`。配置固定 Release tag 和压缩包
  SHA-256，每次从经验证的压缩包解压，校验解压后 SHA-256、ELF 架构和可运行性。
  CI 冒烟校验 domain 与 ipcidr 规则实际内容。
- `kernel-bump.yml` 验证新版本及 AMD64 资产摘要后，把更新提交到固定的 `automation/mihomo-kernel`
  分支并创建 PR，经同一 CI run 的必需检查、CodeQL 分析和文件白名单核验后，由机器人按精确 HEAD
  调用 GitHub 服务端合并 API，不再直接推送，也不让异步授权继承到后续提交。
  切换仓库变量 `MIHOMO_UPDATE_PROVIDER` 为 `renovate` 后，旧升级写入任务停用，
  `security-scan.yml` 在默认分支定期从固定 Release 重新验证内核并维护完整性告警。
- Renovate 内核 PR 在 CI 中核对 Bot 身份、同仓分支、精确 base/head 和配置差异。
  只允许更新 `config.yaml` 的版本和资产摘要，要求版本严格递增且与实时正式 Release 一致，
  并重新下载验证 AMD64 资产和转换内容。Renovate 初始配置需要人工批准更新与合并。
- 同一 tag 下只允许自动补全空摘要；已有非空摘要与上游资产不一致时，自动升级会失败并告警，
  不会直接改写信任锚，必须人工核查后处理。
- 上游规则是不可信文本，不会被当作代码执行，但内容会原样进入发布产物。
- Dependabot 和内核 PR 由私有 `ruleset-deps-merger` GitHub App 的安装令牌在
  同一可信 CI run 的全部必需检查通过后，按当前精确 HEAD 调用 GitHub 服务端 merge API。
  仅允许配置中的分组和同仓受控分支，最终合并仍受 `main` 服务端 ruleset 约束。内部 PR 的文件白名单
  基于捕获的 base/head 提交比较（包括重命名源路径）。事件先只读解析为 PR 编号，同一 PR 的自动与
  人工评估按编号串行，不创建或撤销原生 auto-merge 授权。过期事件只读退出；本 App 的残留旧原生
  请求会显式失败并告警，由上线时一次性人工核验处理。Dependabot 的核验读取异常只报错。Bot 不执行 PR 分支代码，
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
