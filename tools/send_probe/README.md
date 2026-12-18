# 发送接收端（测试用）

只接收发到 **18200** 的报文，并在页面上显示。不跑主程序，也不改流程图。

支持的协议：

| 协议 | 主程序里的地址 |
| --- | --- |
| HTTP | `http://127.0.0.1:18200/hook` |
| WebSocket | `ws://127.0.0.1:18200/` |
| MQTT | `127.0.0.1:18200` |
| S7 | `127.0.0.1:18200` |

演练不会发到这里。要点「流程开始」之后，接收端才会出现新报文。

## 构建和启动

在本目录执行：

```bash
docker compose up -d --build
```

或不用 compose：

```bash
docker build -t send-probe:test .
docker run -d --name send-probe --network host --restart unless-stopped send-probe:test
```

这里用的是主机网络。主程序配置写的是 `127.0.0.1:18200`，接收端必须占这台机器自己的 18200，容器里的 127.0.0.1 和主机不是同一个地址。主程序如果也在 Docker 里，同样要 `--network host`。

浏览器打开 `http://127.0.0.1:18200/`。别的电脑看这台设备时，打开 `http://<设备IP>:18200/`。

终端报文：

```bash
docker logs -f send-probe
```

停掉：

```bash
docker compose down
```
