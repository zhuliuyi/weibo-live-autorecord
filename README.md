# WeiboLiveAutoRecord (Docker Web 版)

轻量级微博直播自动监控与录制 Docker 镜像，内置 Web 管理界面（端口 `8080`），支持网页扫码登录、多架构（`linux/amd64` + `linux/arm64`）、FLV 直播录制、下播自动下载回放、防风控随机抖动与限流退避。

## 快速运行

### 方式一：Docker Compose（推荐）
```bash
docker compose up -d
```
启动后浏览器访问：`http://<你的服务器或NAS IP>:8080`

### 方式二：单行 `docker run`
```bash
docker run -d \
  --name weibo-live-recorder \
  --restart unless-stopped \
  -p 8080:8080 \
  -e TZ=Asia/Shanghai \
  -v $(pwd)/data:/app/data \
  -v $(pwd)/recordings:/app/recordings \
  <你的DockerHub用户名>/weibo-live-autorecord:latest
```

## 如何发布到 Docker Hub

### 方案 A：GitHub Actions 自动构建多架构镜像并推送（无需本地安装 Docker）
1. 将本目录（`WeiboLiveAutoRecordDocker`）上传到一个 GitHub 仓库（默认分支 `main`）；
2. 登录 [Docker Hub](https://hub.docker.com/) -> Account Settings -> Personal access tokens，生成一个 `Read & Write` Token；
3. 在 GitHub 仓库的 `Settings -> Secrets and variables -> Actions` 中新增两个 Secret：
   - `DOCKERHUB_USERNAME`：你的 Docker Hub 用户名
   - `DOCKERHUB_TOKEN`：刚才生成的 Token
4. 推送代码到 `main`（或在 GitHub Actions 页面手动点 **Run workflow**），即自动构建并推送 `linux/amd64` + `linux/arm64` 镜像到 `<用户名>/weibo-live-autorecord:latest`。

### 方案 B：在装有 Docker 的电脑/服务器上手动构建并推送
```bash
docker login
docker buildx create --use --name multiarch || docker buildx use multiarch
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  -t <你的DockerHub用户名>/weibo-live-autorecord:latest \
  --push .
```

## 目录持久化说明
- `/app/data`：存放 `config.yaml`、加密后的 `weibo_cookies.enc`、`key.key`、`live_records.txt`、`replay_urls.txt`
- `/app/recordings`：存放录制的 `.flv` 直播与 `.mp4` 回放文件
