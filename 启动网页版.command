#!/bin/bash
# 双击此文件即可启动「视频爬虫网页版」，并自动打开浏览器。
# 重复双击会自动结束旧的网页版实例（避免端口占用）；也支持透传参数，例如：
#   双击后再手动执行：./启动网页版.command --no-browser
# 首次使用若提示"无法打开"，请在终端执行：chmod +x "启动网页版.command"

cd "$(dirname "$0")" || exit 1

PORT=8765
ARGS=("$@")
for ((i = 0; i < ${#ARGS[@]}; i++)); do
    if [ "${ARGS[$i]}" = "--port" ] && [ $((i + 1)) -lt ${#ARGS[@]} ]; then
        PORT="${ARGS[$((i + 1))]}"
    fi
done

if [ -x ".venv/bin/python" ]; then
    PYTHON=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON="python3"
else
    echo "❌ 未找到 Python，请先安装 Python 3.10+"
    read -r -p "按回车键退出..."
    exit 1
fi

# 端口被旧的网页版实例占用时，先结束旧实例（重复双击时最常见的情况）
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    OLD_PID="$(lsof -nP -tiTCP:"$PORT" -sTCP:LISTEN | head -1 | tr -d '[:space:]')"
    OLD_CMD="$(ps -p "$OLD_PID" -o command= 2>/dev/null)"
    if echo "$OLD_CMD" | grep -q "web_app.py"; then
        echo "检测到旧的网页版实例（PID $OLD_PID），正在停止…"
        kill "$OLD_PID" 2>/dev/null
        for _ in $(seq 1 30); do
            lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1 || break
            sleep 0.2
        done
        if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
            kill -9 "$OLD_PID" 2>/dev/null
            sleep 0.5
        fi
    else
        echo "⚠️  端口 $PORT 被其他程序占用（PID $OLD_PID）："
        echo "    $OLD_CMD"
        echo "    请关闭该程序，或改用其他端口启动："
        echo "    .venv/bin/python web_app.py --port 8766"
        read -r -p "按回车键退出..."
        exit 1
    fi
fi

echo "正在启动网页版（首次启动约 1-2 秒）..."
echo "提示：关闭此窗口或按 Ctrl+C 即可停止服务。"
echo

"$PYTHON" web_app.py "$@"
STATUS=$?

if [ $STATUS -ne 0 ]; then
    echo
    echo "❌ 启动失败（退出码 $STATUS），请检查上方错误信息。"
    read -r -p "按回车键退出..."
fi
