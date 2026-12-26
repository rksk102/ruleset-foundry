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
- Renovate 统一创建 Python、GitHub Actions、工具链、镜像及 Mihomo 更新 PR。
  普通依赖的既定版本分组（含工作流内工具链与容器镜像的版本、摘要更新）和内核升级使用 GitHub 原生 auto-merge，
  漏洞修复由维护者合入。
  合并由 `main` 的服务端 ruleset 控制，CI 完整性检查核对同一 HEAD、run 和 attempt 的八项作业结果。
  原生合并授权按平台实时门禁异步执行，PR 更新后由平台重新判断合并条件。
- Renovate 内核 PR 在 CI 中核对 Bot 身份、同仓分支、精确 base/head 和配置差异。
  只允许更新 `config.yaml` 的版本和资产摘要，要求版本严格递增且与实时正式 Release 一致，
  并重新下载验证 AMD64 资产和转换内容。
- `security-scan.yml` 在默认分支定期从固定 Release 重新下载并验证内核，独立告警作业维护完整性 Issue。
  固定 tag 的资产摘要与配置不一致时巡检失败，必须人工核查信任锚。
- 上游规则是不可信文本，不会被当作代码执行，但内容会原样进入发布产物。
- 自动化使用最小权限，Renovate 受仓库分支保护约束。规则发布由独立流水线使用 `GITHUB_TOKEN` 执行。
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
