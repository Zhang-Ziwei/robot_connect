# 发送接收端。只收 18200 上的 HTTP / WebSocket / MQTT / S7，并在页面上显示。
# 不包含主程序。测试时和主程序跑在同一台机器上。
#
# 构建（在本目录）:
#   docker build -t send-probe:test .
#
# 运行。必须用主机网络，主程序配置里的 127.0.0.1:18200 才会打到这个容器:
#   docker run -d --name send-probe --network host --restart unless-stopped send-probe:test
#
# 浏览器打开 http://127.0.0.1:18200/ 或 http://<设备IP>:18200/
# 看报文: docker logs -f send-probe

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8

WORKDIR /app

COPY probe.py /app/probe.py

EXPOSE 18200

CMD ["python", "-u", "/app/probe.py"]
