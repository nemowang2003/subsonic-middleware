# 网易云 Subsonic 服务

在电脑上运行本服务，再从 Tempus 连接。可以搜索网易云歌曲、串流和下载，并在电脑上保存和编辑歌单。电脑保存 SQLite 歌单和曲目信息，手机负责保存离线音频。部署只需这一个服务。

Tempus 的搜索可返回歌曲、专辑和歌手。打开专辑可查看曲目，打开歌手可查看专辑列表。
播放页的歌词按钮可显示从网易云按需获取的原文歌词。有时间戳的歌词会随播放进度滚动。

## 启动

在项目目录中运行以下命令。把 `--host` 设为手机能访问的监听地址。

```bash
read -rsp 'Subsonic password: ' SUBSONIC_PASSWORD
printf '\n'
export SUBSONIC_PASSWORD
uv run --locked subsonic-middleware --host 0.0.0.0 --port 4533
```

在 Tempus 添加一个 Subsonic 服务器。服务器地址填电脑上可访问的 URL，例如 `http://192.168.1.10:4533`。默认用户名是 `music`，密码是启动时输入的密码。Tempus 会自行添加 `/rest`。公网访问建议由 HTTPS 反向代理提供。

| 环境变量 | 用途 | 默认值 |
| --- | --- | --- |
| `SUBSONIC_AUTH` | 设为 `disabled` 可关闭应用内认证 | `required` |
| `SUBSONIC_PASSWORD` | 服务登录密码 | 启用认证时必填 |
| `SUBSONIC_USERNAME` | 服务登录用户名 | `music` |
| `SUBSONIC_DATABASE` | SQLite 文件路径 | `subsonic.sqlite3` |
| `SUBSONIC_MEDIA_MODE` | 音频由服务代理或重定向到 CDN，可设为 `proxy` 或 `redirect` | `proxy` |
| `SUBSONIC_SOURCES` | 按优先顺序排列的解析源 | `byfuns,gdstudio` |
| `SUBSONIC_BYFUNS_URL` | Byfuns 解析接口 | `https://api.byfuns.top/1/` |
| `SUBSONIC_GDSTUDIO_URL` | GD 音乐台解析接口 | `https://music-api.gdstudio.xyz/api.php` |

如果已经用 Tailscale 等方式限制入口访问，可以设置 `SUBSONIC_AUTH=disabled`。
所有能访问入口的客户端都可以读写同一份歌单。Tempus 的表单仍需填写用户名 `music`
和任意非空占位密码。

## 音源切换

服务按网易云歌曲 ID 查找音频，两家解析器都请求标准音质。解析超时、返回试听标记、媒体请求失败或返回明显偏小的音频时，服务会尝试下一个来源。成功响应通过 `X-Audio-Source` 标注所用解析源。两家返回的音频都可以来自同一个网易云 CDN。

服务通过 Range 支持拖动进度。它会短期记住某首歌选用的媒体地址，优先复用同一音频。如果已选地址在续传时失效，从头重试会重新选择来源。歌单只保存稳定歌曲 ID，重启后的播放会重新解析。

设为 `SUBSONIC_MEDIA_MODE=redirect` 后，服务验证音源并返回临时 HTTPS 跳转，手机直接从 CDN 播放和下载。Tempus 需要能够访问该 CDN。如果手机端到 CDN 的连接有问题，可以改回 `proxy`。

[Byfuns 接口](https://www.byfuns.top/zh-cn/APIdoc/1/) · [GD 音乐台](https://music.gdstudio.xyz/) · [Subsonic 接口](https://opensubsonic.github.io/docs/)

## 验证

```bash
uv run --locked python -m unittest discover -s tests -v
```

可以在 Tempus 搜索「さらってほしいの」，选择ヒトリエ原版，拖动进度并加入歌单。重启服务后重新打开歌单，再下载歌曲并开启飞行模式验证离线播放。
