<div align="center">

<h1>ruleset-foundry</h1>

<p><strong>从上游开源规则自动合并、去重并构建为 mihomo 规则集（.txt / .mrs）</strong></p>

<p><sub>定时自动构建（具体时间见 Actions 运行记录） · 按 <code>block &gt; direct &gt; policy</code> 策略分组</sub></p>

<p>
  <a href="https://github.com/rksk102/ruleset-foundry/actions">
    <img src="https://img.shields.io/github/actions/workflow/status/rksk102/ruleset-foundry/pipeline.yml?style=flat-square&label=Build" alt="Build status">
  </a>
</p>

</div>

## 快速开始

推荐使用 `.mrs` 二进制规则集（加载快、内存占用低）；`.txt` 文本规则集同样提供，见[产物清单](https://github.com/rksk102/ruleset-foundry/tree/artifacts)。
把以下内容并入 mihomo 配置即可使用（规则书写顺序即匹配优先级 `block > direct > policy`）：

<details>
<summary><b>完整配置示例</b>（点击展开）</summary>

```yaml
rule-providers:
  block:
    type: http
    behavior: domain
    format: mrs
    url: "https://cdn.jsdelivr.net/gh/rksk102/ruleset-foundry@artifacts/merged-rules-mrs/block/domain/rksk102/all-adblock.mrs"
    path: ./ruleset/block.mrs
    interval: 86400
  direct:
    type: http
    behavior: ipcidr
    format: mrs
    url: "https://cdn.jsdelivr.net/gh/rksk102/ruleset-foundry@artifacts/merged-rules-mrs/direct/ipcidr/rksk102/all-cnip.mrs"
    path: ./ruleset/direct.mrs
    interval: 86400
  policy:
    type: http
    behavior: domain
    format: mrs
    url: "https://cdn.jsdelivr.net/gh/rksk102/ruleset-foundry@artifacts/merged-rules-mrs/policy/domain/rksk102/all-proxy.mrs"
    path: ./ruleset/policy.mrs
    interval: 86400

rules:
  - RULE-SET,block,REJECT
  - RULE-SET,direct,DIRECT
  - RULE-SET,policy,PROXY
```

</details>

> [!NOTE]
> 以上链接走 jsDelivr CDN，内容更新最长滞后 **12 小时**。需要最新内容时，把 URL 中的
> `cdn.jsdelivr.net/gh/rksk102/ruleset-foundry@artifacts` 换成
> `raw.githubusercontent.com/rksk102/ruleset-foundry/artifacts`（约 5 分钟缓存）。

下载最新整包请前往 [最新 Release](https://github.com/rksk102/ruleset-foundry/releases/latest)。

<details>
<summary><b>规则语义：domain 写法对照</b>（点击展开）</summary>

策略顺序固定为 `block > direct > policy`。`domain` 规则中的写法含义如下：

| 写法 | `example.com` | `www.example.com` | `a.b.example.com` |
| :--- | :---: | :---: | :---: |
| `+.example.com` | ✅ | ✅ | ✅ |
| `.example.com` | ❌ | ✅ | ✅ |
| `example.com` | ✅ | ❌ | ❌ |
| `*.example.com` | ❌ | ✅ | ❌ |
| `*.*.example.com` | ❌ | ❌ | ✅ |

</details>

## 版本与完整性

> [!WARNING]
> 产物每次以孤立提交**强制推送**到 `artifacts` 分支，历史会被重写，**不适合固定 commit**。
> 需要固定版本或整包下载请使用 [Releases](https://github.com/rksk102/ruleset-foundry/releases)
> （含 `merged-rules-*.zip` 与 `SHA256SUMS`；校验前先解压 zip，再执行 `sha256sum -c SHA256SUMS`）。

Releases 仅适合**短期固定**：默认只保留最近 30 天，过期的 Release 与 tag 会在**后续成功运行的发布收尾（包括无内容变化轮次）**
中清理（不是独立的每日定时任务）；需要长期使用时请跟随
[`latest`](https://github.com/rksk102/ruleset-foundry/releases/latest) 或自行镜像产物。

## 安全与许可

脚本与工作流以根目录 [LICENSE](LICENSE) 中的 MIT 许可发布。规则产物按上游规则数据的许可证分发，
并随 `artifacts` 分支和 Release ZIP 提供 `THIRD-PARTY-NOTICES`、`LICENSES/GPL-3.0.txt`
以及本次构建使用的 `sources.urls` 快照。规则内容来自上游项目，使用前请自行确认其许可与准确性。
漏洞请通过 [SECURITY.md](SECURITY.md) 的私密入口报告。

---

<sub>本文件由 `scripts/gen_readme.py` 自动生成，请勿直接编辑。</sub>
