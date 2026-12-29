# 写完文件，进程就被杀了

一个文件恢复实验。这里保留了实验当时的运行时和文件工具，主程序用的是项目根目录里的 `dqx/`。

在项目根目录执行下面两行命令。实验会在临时目录写文件并中断子进程，需用 macOS 或 Linux。

```sh
cd labs/file-recovery
uv run python -m pytest -q tests/test_file_recovery.py
```

先看[进程中断的测试](tests/test_file_recovery.py#L86)。文件已经替换，数据库还没保存回执。重启后，程序拿什么判断能不能再写一次？

再看[旧任务晚回来的测试](tests/test_file_recovery.py#L119)。第二版已经保存，第一版的写入这时才继续。测试分别在放行前后读取文件，检查旧任务有没有把新内容盖掉。
