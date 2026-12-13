# UniShare Android 壳

最小 WebView 壳：加载你自己部署的 UniShare 服务页面，本身不含行情逻辑。

- 首次启动填写服务器地址（如 `http://192.168.1.10:8765`），保存在本地。
- 长按返回键可修改地址。
- 允许明文 HTTP（局域网部署常用）；公网部署建议走 HTTPS 反代。

## 构建

需要 JDK 17 与 Android SDK 34。CI（GitHub Actions）会在打 tag 时自动构建
APK 并上传到 Release。本地构建：

```bash
cd android
gradle assembleRelease   # 或用 Android Studio 打开本目录
# 产物：app/build/outputs/apk/release/app-release.apk
```

默认使用 debug 签名以便直接安装；正式分发请在 `app/build.gradle` 中
换成自己的 keystore 签名配置。
