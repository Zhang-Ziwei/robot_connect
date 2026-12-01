# 覆盖已停止的调度容器

把 `robot_connect/` 里的文件复制进一个已经停止的 Docker 容器，同名文件会被盖掉。

## 准备

1. 把要更新的文件放进 `robot_connect/`。目录按容器里的 `/app` 来放。例如要换流程图，就放：

```text
robot_connect/programs/KAIAO_FLOW/flows/kaiao_pick_component_to_sp.json
```

2. 确认容器已经停止：

```bash
docker stop 容器名
```

## 运行

在仓库根目录执行，把容器名换成现场那一个：

```bash
tools/docker_overlay/docker_overlay.sh 容器名
```

已经进入 `docker_overlay` 目录时，要在前面加 `./`，否则系统不会在当前目录里找这个脚本：

```bash
chmod +x docker_overlay.sh
./docker_overlay.sh 容器名
```

默认写到容器里的 `/app`。要写到别的目录时加上第二个参数：

```bash
./docker_overlay.sh 容器名 /app
```

完成后容器仍是停止的。确认无误再启动：

```bash
docker start 容器名
```

容器正在运行时脚本会拒绝执行。`robot_connect/` 里没有文件时也会拒绝。`.gitkeep` 不会被复制。

容器里有、而 `robot_connect/` 里没有的文件会留下来。挂载的 `/config` 不在这次复制范围内。
