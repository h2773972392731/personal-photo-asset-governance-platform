# 照片资产治理平台使用说明

Mac 上的照片治理页面和 FastAPI 共用 18082。Django 提供照片治理页面，根目录的 `fastapi/` 包含独立 API 服务的代码、镜像和 Compose 配置。

## 启动 18082

1. 打开 Docker Desktop。
2. 用 `mount` 确认 `/Users/zhuqy/PhotoReadMount` 已挂载。若尚未挂载，在终端运行以下命令，并在提示时输入 `photo_read` 的 SMB 密码。

   ```bash
   /sbin/mount_smbfs -s -o ro \
     '//photo_read@192.168.0.110/SHARED_RESOURCES' \
     "$HOME/PhotoReadMount"
   ```

3. 从项目目录启动 Compose 服务。首次运行或更新 API 依赖后，先构建 API 镜像。

   ```bash
   cd /Users/zhuqy/to-do-project/personal-photo-asset-governance-platform

   photo_compose() {
     PHOTO_SMB_CREDENTIALS_FILE="$PWD/.local/finder-pilot/smb-operator.json" \
       docker compose --env-file .local/finder-pilot/compose.env \
       -p photo-governance-finder-pilot \
       -f compose.yaml \
       -f .local/finder-pilot/finder.compose.yaml \
       -f .local/finder-pilot/executor.compose.yaml \
       -f fastapi/compose.yaml "$@"
   }

   photo_compose build api
   photo_compose up -d --wait
   ```

## 使用

- 在 [照片资产治理](http://127.0.0.1:18082/) 登录。在「盘点总览」选择照片来源和扫描方式，在「照片索引」查看在库照片，在「重复审核」保存去留决定。隔离、恢复和永久删除的审批入口位于「操作批次」。
- 登录后打开 [FastAPI 交互文档](http://127.0.0.1:18082/api/v1/docs)。展开接口并点击 **Try it out**。扫描和照片接口使用当前浏览器的 Django 登录会话，匿名访问返回 401。

| 接口 | 用途 |
| --- | --- |
| `GET /api/v1/healthz` | 检查 FastAPI 是否响应 |
| `GET /api/v1/scans/{scan_id}` | 查询正式扫描的状态和进度 |
| `GET /api/v1/photos/{photo_id}` | 查询在库照片的索引信息 |

在「盘点总览」等待扫描时，可从浏览器网络面板的 `/scans/<编号>/status/` 取得扫描编号。在「照片索引」用新标签页打开缩略图，可从地址 `/previews/<编号>/thumb/` 取得照片编号。

## 检查和停止

```bash
curl -fsS http://127.0.0.1:18082/healthz/
curl -fsS http://127.0.0.1:18082/api/v1/healthz
photo_compose ps
photo_compose stop
```
