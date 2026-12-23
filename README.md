# 个人照片资产治理平台

第一阶段将 Windows 照片目录以只读方式交给 Linux 扫描，在 Mac 浏览器查看索引、对比完全重复的照片并保存去留决定。Compose 中的 PostgreSQL 保存路径、元数据、SHA-256、扫描状态和审核记录。照片预览写入独立缓存卷。

## 启动

在开发机打开项目，准备一个只含测试副本的目录。默认使用项目下的 `.local/photos`。

```bash
mkdir -p .local/photos
cp -n .env.example .env
openssl rand -hex 32
openssl rand -hex 24
```

将生成的两个值分别填入 `.env` 的 `PHOTO_SECRET_KEY` 和 `POSTGRES_PASSWORD`。`PHOTO_SOURCE_DIR` 指向照片目录。首次启动时创建审核账号。

```bash
docker compose up -d --build --wait
docker compose exec web python manage.py createsuperuser
```

在浏览器打开 `http://127.0.0.1:8080`。准备两份名字或目录不同、内容相同的测试照片，登录后点击「开始扫描」。扫描完成后进入「重复审核」，从组内选择拟隔离照片，或点击「只保留这张」，然后保存。重开该组可查看已保存的选择。

默认 Compose 提供扫描、审核和预览。部署 Debian 文件操作配置后，可以在同一网页确认隔离、恢复和永久删除。

### 在 Mac 上复测试扫目录

现有 Mac 试扫项目通过 `.local/windows-pilot/compose.env` 将 Windows 共享里的 `测试照片/2026-11` 只读绑定到容器。针对已启用 DBeaver 本机端口的这个实例，从项目目录更新镜像：

```bash
docker compose --env-file .local/windows-pilot/compose.env \
  -p photo-governance-windows-pilot \
  -f compose.yaml -f .local/windows-pilot/dbeaver.compose.yaml \
  up -d --build --wait
```

在 Mac 浏览器打开 `http://127.0.0.1:18080/`，用现有试扫账号登录。从「盘点总览」先点「全量测速」，等完成后再点「增量扫描」。全量测速重读已有文件的元数据并重新计算 SHA-256，也会保留对应照片的索引编号。增量扫描复用大小与修改时间相同的文件指纹。

页面的「扫描测速记录」显示运行耗时、照片数量、平均速度和完整读取量。读取量统计成功计算指纹的文件字节，包括关联的附属文件。Mac 的实测覆盖 Mac 上的 SMB 挂载和 Docker Desktop，Debian 部署后可用同一目录测量那套环境的速度。

试扫账号也可以打开「操作批次」预览。先在「重复审核」保存拟隔离选择，再查看文件清单。确认执行入口在启用 Windows 操作账号的部署中提供。

## 在 VMware Linux 连接 Windows

Windows 端使用只读 SMB 账号和相应的文件权限。Linux 挂载目录设为只读，Compose 会再次以只读方式绑定照片目录。启动前用 `findmnt` 检查实际的 SMB 挂载和 `ro` 标志。运行应用的容器用户 UID 为 `10001`，CIFS 挂载应允许该用户读取目录和文件。

多个来源可挂在 Linux 的同一父目录下。以下是 `.env` 示例。

```dotenv
PHOTO_SOURCE_DIR=/mnt/photo-sources
PHOTO_SOURCES='{"desktop":"/photos/desktop","backup":"/photos/backup"}'
```

默认 Nginx 只监听 Linux 的回环地址。可以从 Mac 通过 SSH 转发访问 Windows 上的 Linux 虚拟机。

```bash
ssh -N -L 8080:127.0.0.1:8080 linux-user@linux-vm
```

连接后打开 Mac 上的 `http://127.0.0.1:8080`。若 Mac 的 `8080` 已被占用，将上面命令中 `-L` 后的第一个端口改为 `18080`，从浏览器访问对应端口。

## Debian 正式配置与 Windows 文件操作

正式实例由 Mac 浏览器访问 Debian 的 HTTPS 地址。Debian 用两个账号访问 Windows SMB。只读账号用于现有照片挂载，独立操作账号仅交给执行容器。Windows 通过 SMB 原生处理同卷移动和删除。

### Windows 共享和目录

- 用独立的测试副本开始。在同一 NTFS 卷创建照片目录和隔离区，例如 `D:\PhotoPilot\Library` 和 `D:\PhotoPilot\Quarantine`。
- 把 `Library` 共享为只读扫描入口。把父目录 `PhotoPilot` 共享为单独的 `PhotoOps` 操作入口。限制操作账号能访问的目录，并为读取、移动、恢复和删除配置对应的 NTFS 权限。操作账号使用普通 Windows 本地账号。
- 操作共享支持加密的 SMB 3.1.1。Windows 上的共享与 NTFS 权限都需要允许批准的文件操作。把 `Library` 的只读共享挂载到 Debian，再以该挂载配置 `PHOTO_SOURCE_DIR`。核对两个入口实际对应同一个 `Library`。

### Debian 环境配置

基于已有的 `.env` 增加这些字段。以下 IP 和证书路径请替换为部署环境的值。为 Nginx 准备一张 Mac 信任、且包含访问 IP 或主机名的 TLS 证书。

```dotenv
PHOTO_SOURCE_DIR=/mnt/photo-sources/windows
PHOTO_SOURCES='{"windows-test":"/photos"}'
PHOTO_OPERATION_ROOTS='{"windows-test":{"server":"192.168.0.110","share":"PhotoOps","library":"Library","quarantine":"Quarantine"}}'
PHOTO_ALLOWED_HOSTS=192.168.0.120
PHOTO_HTTPS_BIND_IP=192.168.0.120
PHOTO_TLS_CERT_FILE=/etc/photo-governance/tls/cert.pem
PHOTO_TLS_KEY_FILE=/etc/photo-governance/tls/key.pem
PHOTO_SMB_CREDENTIALS_FILE=/etc/photo-governance/smb-operator.json
```

`PHOTO_OPERATION_ROOTS` 的键与 `PHOTO_SOURCES` 一致。`library` 和 `quarantine` 是相对于操作共享的目录。多个盘可分别映射到不同的操作共享，每个共享配置同卷隔离区。

操作凭据文件只在 Debian 上创建，格式为 `{"username":"WINDOWS-PC\\photo_ops","password":"实际密码"}`。文件由管理员控制，并给容器 UID `10001` 读取权限，例如在 Debian 设为属主 `10001`、权限 `0400`。Compose 仅把该文件交给执行容器。

```bash
findmnt --target /mnt/photo-sources/windows -o SOURCE,FSTYPE,OPTIONS
sudo docker compose -f compose.yaml -f compose.windows.yaml config --quiet
sudo docker compose -f compose.yaml -f compose.windows.yaml up -d --build --wait
```

使用支持 `!override` 的 Docker Compose 2.24.4 或更新版本。正式配置只发布 Nginx HTTPS。应用、执行容器和数据库通过 Compose 内部网络通信。登录后，用拥有「可以审批照片文件操作」权限的账号进入「重复审核」。

### 首次验收

1. 用 Mac 访问 Debian 的 HTTPS 地址，打开照片缩略图和完全重复组。浏览器的项目请求均应来自该 HTTPS 地址。
2. 保存一组完全重复照片的去留决定，点「预览隔离批次」，核对清单再确认。确认后可以在「操作批次」查看进度和 Windows 复核结果。
3. 在已完成的隔离批次中预览并确认恢复。再次隔离后，选择「预览永久删除」，输入新批次编号批准。核对保留文件内容及隔离区中的实际文件。
4. Windows 共享出现文件占用、断线或部分完成时，在 Debian 网页查看状态。允许重试的批次会先比较已记录的文件标识和实际路径，再继续执行。

## 扫描和审核规则

- 普通照片以 SHA-256 判断完全重复。资产带附属文件时，其类型和内容也要一致。扫描任务可暂停和继续，重新扫描会复用大小与修改时间均相同的文件指纹。
- 支持 JPEG、HEIC/HEIF、PNG、TIFF、WebP，以及有内嵌预览的 DNG。同目录中，Live Photo 通过内容标识配对；只有同名且标识不明确的 MOV 进入异常页。唯一同名的 AAE 和 XMP 随照片一起参与查重。未读取到拍摄时间时，审核页直接显示缺失状态。
- 来源访问异常时保留该来源的旧索引，并在「扫描异常」列出路径和原因。组内成员或附属文件路径变化后，该组需要重新审核。每组至少保留一份。
- 索引和审核记录存在 Compose 的 `postgres-data` 卷，可再生成的预览存在 `preview-data` 卷。备份审核记录时使用 PostgreSQL 备份工具。

## 本机测试

使用 Python 3.12 或兼容版本。测试用临时照片和隔离的 SQLite 测试库运行，Compose 部署使用 PostgreSQL。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
PHOTO_DEBUG=1 PHOTO_DATABASE=sqlite .venv/bin/python manage.py test catalog
```
