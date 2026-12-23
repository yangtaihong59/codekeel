"""`codekeel check`：规则 K1–K8、待建检查、基线与接口锁；入口是 `check.runner.run_check`。

这里不导入任何子模块：`codekeel.view` 的查询服务会调用 `check.runner`，`check.runner` 又要用 `view.cards`，
在包初始化里导入 `runner` 会让这两个包互相等待。
"""
