# Contributing

感谢你关注 DeterminFlow 官方 Plugin。

本仓库目前不接受外部代码贡献，只收问题反馈。Bug 或功能建议请开 Issue，写明 Plugin 版本、
复现条件和期望行为，不要附上真实小说数据、API Key 或密码。

## 维护者约定

- 新 Workflow 应有明确输入、输出、失败策略和不依赖真实凭据的测试。
- 不要提交真实小说数据、API Key、密码或本地绝对路径。
- 改动 Bishu 资源后必须运行 Core Workflow 校验器和插件测试。

```bash
export PYTHONPATH=/path/to/determinflow:/path/to/DeterminFlow-Plugins/plugins/bishu-novel
python -m pytest -q plugins/bishu-novel/tests
python /path/to/determinflow/src/core/defaults/skills/workflow-guide/scripts/validate_definition.py \
  plugins/bishu-novel/resources/workflows
```

提交信息使用 Conventional Commits，例如 `fix(bishu): reject stale chapter version`。
