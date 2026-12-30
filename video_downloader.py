
import os
import yt_dlp
from pathlib import Path
import asyncio

# 默认下载路径（跨平台，可在运行时输入其他路径）
DEFAULT_DOWNLOAD_DIR = str(Path.home() / 'Downloads' / '视频爬虫')


def download_video(url, output_path=DEFAULT_DOWNLOAD_DIR, quality='best', sessdata=None):
    """
    下载视频

    Args:
        url (str): 视频URL
        output_path (str): 下载保存路径，默认为 ~/Downloads/视频爬虫
        quality (str): 视频质量，默认为 'best'
        sessdata (str): B站SESSDATA cookie，可选

    Returns:
        str: 下载文件的路径
    """
    # 转换移动端URL为桌面版
    if 'm.bilibili.com' in url:
        url = url.replace('m.bilibili.com', 'www.bilibili.com')

    # 创建下载目录
    Path(output_path).mkdir(parents=True, exist_ok=True)

    # 首先尝试使用yt-dlp
    try:
        return download_with_yt_dlp(url, output_path, quality, sessdata)
    except Exception as e:
        print(f"yt-dlp下载失败: {e}")
        print("尝试使用bilibili-api...")
        return download_with_bilibili_api(url, output_path, quality, sessdata)

def download_with_yt_dlp(url, output_path, quality, sessdata):
    captured_paths = []

    # 配置下载选项
    ydl_opts = {
        'format': quality,
        'outtmpl': os.path.join(output_path, '%(title)s.%(ext)s'),
        'progress_hooks': [progress_hook],
        # yt-dlp 在合并/移动完成后回调，参数是最终的真实文件路径。
        'post_hooks': [captured_paths.append],
        'socket_timeout': 60,  # 增加超时时间
        'http_headers': {
            'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1',
            'Referer': 'https://www.bilibili.com/',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6',
            'Accept-Encoding': 'gzip, deflate, br',
            'DNT': '1',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'Sec-Fetch-User': '?1',
            'Cache-Control': 'max-age=0',
        },
    }

    cookie_jar = None
    if sessdata:
        # 旧代码的 `cookies: {'SESSDATA': ...}` 不是 yt-dlp 合法选项，会被忽略。
        # 复用主爬虫的 cookiejar 构造，保证 api.bilibili.com 也带登录态。
        from bilibili_crawler import BilibiliCrawler

        cookie_jar = BilibiliCrawler(sessdata=sessdata)._build_ytdlp_cookiejar()

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        if cookie_jar is not None:
            ydl.cookiejar = cookie_jar
        # 获取视频信息
        info = ydl.extract_info(url, download=False)
        title = info.get('title', 'video')
        print(f"\n准备下载: {title}")

        # 下载视频
        ydl.download([url])

        # 返回真实落盘路径（不能自己用 title 拼：yt-dlp 会做文件名清理/截断）
        for path in reversed(captured_paths):
            if path and os.path.isfile(path):
                return os.path.abspath(path)
        try:
            prepared = ydl.prepare_filename(info)
        except Exception:
            prepared = None
        if prepared and os.path.isfile(prepared):
            return os.path.abspath(prepared)
        raise RuntimeError("下载完成但未找到输出文件")

def download_with_bilibili_api(url, output_path, quality, sessdata):
    # bilibili-api 是可选依赖：延迟导入，不能因为没装它就让整个 CLI 启动失败。
    from bilibili_api import video, Credential

    # 提取bvid
    if 'bvid=' in url:
        bvid = url.split('bvid=')[1].split('&')[0]
    elif '/video/' in url:
        bvid = url.split('/video/')[1].split('/')[0].split('?')[0]
    else:
        raise ValueError("无法提取bvid")

    # 创建Credential
    credential = None
    if sessdata:
        credential = Credential(sessdata=sessdata)

    async def download_async():
        # 创建视频对象
        v = video.Video(bvid=bvid, credential=credential)

        # 获取视频信息
        info = await v.get_info()
        title = info['title']
        print(f"\n准备下载: {title}")

        # 下载视频
        # bilibili-api下载到当前目录，需要移动
        download_path = await v.download(path=output_path)
        
        return download_path

    return asyncio.run(download_async())

def progress_hook(d):
    """下载进度回调函数"""
    if d['status'] == 'downloading':
        percent = d.get('_percent_str', 'N/A')
        speed = d.get('_speed_str', 'N/A')
        print(f"\n下载进度: {percent} | 速度: {speed}", end='', flush=True)
    elif d['status'] == 'finished':
        print("\n下载完成，正在处理...")

def main():
    """主函数"""
    print("=" * 50)
    print("视频下载器")
    print("=" * 50)

    while True:
        print("\n选项:")
        print("1. 下载视频")
        print("2. 退出")

        choice = input("\n请选择操作 (1/2): ").strip()

        if choice == '1':
            url = input("\n请输入视频URL: ").strip()
            if not url:
                print("URL不能为空！")
                continue

            output_path = input(f"请输入保存路径 (直接回车使用默认路径 '{DEFAULT_DOWNLOAD_DIR}'): ").strip()
            output_path = output_path if output_path else DEFAULT_DOWNLOAD_DIR

            print("\n可选质量:")
            print("1. 最佳质量 (best)")
            print("2. 最差质量 (worst)")
            print("3. 最佳音频 (bestaudio)")
            print("4. 最佳视频 (bestvideo)")

            quality_choice = input("\n请选择质量 (1-4，直接回车使用默认 'best'): ").strip()
            quality_map = {
                '1': 'best',
                '2': 'worst',
                '3': 'bestaudio',
                '4': 'bestvideo'
            }
            quality = quality_map.get(quality_choice, 'best')

            print("\n开始下载...")
            result = download_video(url, output_path, quality)

            if result:
                print(f"\n视频已保存到: {result}")
            else:
                print("\n下载失败，请检查URL是否正确或网络连接是否正常")

        elif choice == '2':
            print("\n感谢使用，再见！")
            break

        else:
            print("\n无效的选择，请重新输入！")

if __name__ == '__main__':
    main()
