# 课题组论文日报：个人订阅

把 [个人订阅单](form.html) 下载到本地，用浏览器打开。每人填自己的英文关键词、期刊、收件邮箱和每期条数，然后把导出的 JSON 私下交给维护者。表单不会上传信息，也不需要 GitHub 账号。熟悉 JSON 的成员可以直接复制 [示例](example.json)。例如，截图里的三个关键词和 Journal of Fluid Mechanics / Nature / Science 已写成示例。

- **命中其一**（`any`）：收跨期刊关键词命中项，也收关注期刊的新文章。
- **同时命中**（`both`）：只收关注期刊中命中至少一个关键词的论文。
- 关键词匹配标题及摘要，不会自动扩展同义词；建议把确切英文词组逐条填上。排除词对两种方式都有效。
- 内置期刊目录支持正式名称（如 Journal of Fluid Mechanics、Nature、Science、Powder Technology、Corrosion Science）；其他期刊填 ISSN，例如 `0022-1120`。只推有 DOI 和可核对摘要的论文，每期最多 3 篇。

## 维护者

1. 先核实对方确实要收信，再将配置保存为 `subscriptions/members/个人代号.json`；修改时保留同一个文件名。仓库必须保持私有，配置包含收件地址，仓库协作者可见。勿收集邮箱密码。
2. `python cloud/github_digest.py --validate-members` 检查字段、地址重复和基本格式；采集阶段还会检查期刊是否可解析。建议先预览。GitHub 为每份配置读取独立的查询、候选、摘要和去重账本；预览邮件使用替代地址，不会寄出。
3. 要启用成员投递，先完成无人值守预览验收，确认成员同意。只有 `email_enabled: true`、GitHub Actions 仓库 Secret `DIGEST_APPROVED_RECIPIENTS` 中代号和邮箱正好匹配（例：`{"li-ming":"member@example.com"}`），且仓库的变量 `DIGEST_GROUP_LIVE=yes`、`DIGEST_AUTOMATION=live`、`DIGEST_LIVE_APPROVED=yes` 都已开启时才会寄出。当前只启用已经同意的原试点 Outlook 地址；它只需要自己的邮件开关，不走组发准入。不抄送他人。撤下 Secret 中的条目或关闭个人开关即可停发；更换收件地址必须重新批准。
4. 初版最多八份成员配置。如果某份配置使用原试点地址，旧试点入口自动停用；该配置的证据及解读单独存放，但复用原试点的历史账本，防止过往 DOI 重发。GitHub 采集和发信仍用现有设定；Dot 仅按当天证据包写中文摘要。各成员间同篇可各投一次，对同一个成员不会重复。当天改配置后，从下一次使用该配置的采集起生效，旧包不继续寄。没有合格文献时不发空邮件；日常不需要维护者逐封审查。主分支配置变更会先触发采集，不会触发真发。
