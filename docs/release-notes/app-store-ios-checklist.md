# App Store / iOS 账号清单（领翼golf）

> 与向野而生共用组织账号；本应用独立 Bundle ID。  
> Team ID：`H5ZY5QNKRW`（Beijing Siwujie Holdings Co., Ltd.）  
> Bundle ID：`cn.birdieai.birdieApp`  
> 显示名：领翼golf

---

## 1.0.3（Build 10）挥杆报告联动

- 沿用线上 1.0.2 的 Bundle ID、生产 API 和审核通过后自动发布设置。核对归档包版本、签名和 App Store Connect 关联的构建号。
- 报告将没有可靠读数的阶段标为「未测得」，允许回看。比较两次挥杆时，只对双方都有读数的阶段计算差值。确认实测 50 分仍正常显示。
- 保留原商店资料、11 张截图和审核联系信息，更新简体中文、美式英文版本说明。
- 2026-12-15 16:55:15（北京时间）已提交审核。App Store Connect 回读确认 1.0.3 和审核单均为 `WAITING_FOR_REVIEW`，关联 Build 10 为 `VALID`，审核通过后自动发布。提交时尚未上架。
- 审核单 `15870985-9cb3-44ad-a64d-558a7cc1d912`，构建 `8986fd2e-3276-49bc-949c-c343007c5679`。Flutter 测试 9 项通过，静态检查通过。本轮未做 iPhone 真机回归。
- 本版最低系统为 iOS 15。Xcode 27.2 将 WechatOpenSDK 链接为 iOS 15，旧脚本写死 13.0 会导致苹果校验报 90208。归档时通过 `xcrun vtool -show-build` 读取实际最低版本，对齐框架的 `MinimumOSVersion` 并重签。导出后已核对主程序和全部五个内嵌框架。

## 工程侧（仓库已对齐）

| 项 | 状态 |
|----|------|
| `DEVELOPMENT_TEAM` | `H5ZY5QNKRW` |
| Sign in with Apple + Associated Domains | `app/ios/Runner/Runner.entitlements` |
| AASA | `H5ZY5QNKRW.cn.birdieai.birdieApp` → `https://api.birdieai.cn/.well-known/apple-app-site-association` |
| 服务端 `APPLE_BUNDLE_ID` | 须为 `cn.birdieai.birdieApp`（勿用旧 `com.xiaoniaoai.app`） |

---

## 你需要在浏览器完成（约 15 分钟）

### 1. 确认用组织账号登录

[developer.apple.com/account](https://developer.apple.com/account) → 顶部应为 **Organization** / Team `H5ZY5QNKRW`（勿选个人 Personal Team）。

### 2. 创建 App ID（若尚未有）

1. [Identifiers](https://developer.apple.com/account/resources/identifiers/list) → **+** → App IDs → App  
2. Description：`Birdie AI`（勿用中文）  
3. Bundle ID（Explicit）：`cn.birdieai.birdieApp`  
4. Capabilities 勾选：
   - **Sign In with Apple**
   - **Associated Domains**
5. Register  

> 向野而生是 `cn.wildism.xiangyeApp`，本 App 是另一条 Identifier，互不覆盖。  
> **2026-08-01**：已在组织 Team `H5ZY5QNKRW` 下创建（Description=`Birdie AI`）。

### 3. Xcode 签名

1. 用组织账号登录 Xcode → Settings → Accounts  
2. 打开 `app/ios/Runner.xcworkspace`  
3. Signing & Capabilities → Team 选 **H5ZY5QNKRW**  
4. 真机/Archive 一次，确认自动描述文件含 Sign in with Apple

### 4. App Store Connect（上架时）

1. [App Store Connect](https://appstoreconnect.apple.com/) → 我的 App → **+** → **新建 App**  
2. 平台：勾选 **iOS**  
3. 名称：`领翼golf`  
4. 主要语言：**简体中文**  
5. Bundle ID：选 `cn.birdieai.birdieApp`（若列表没有，等 Identifier 同步几分钟后再试）  
6. SKU：`birdie-ios-001`  
7. 用户访问权限：**完全访问**  
8. 创建  

> 真机闭环验收：2026-08-02 通过（登录 / 首页 / 拍摄出报告 / 原片播放 / 教练 / 训练）。

### 5. 微信开放平台（真微信登录）— **上线后做**

移动应用 Universal Links：`https://api.birdieai.cn/app/`（与 AASA paths 一致）。  
当前策略：先 TestFlight / 上架，用 **Sign in with Apple**；微信登录后补。

### 6. 打 IPA → TestFlight（当前主线）

前置：§4 App Store Connect 应用已创建。  
**2026-08-02**：ASC 已有应用；IPA **1.0.0+2** 已用 Transporter 上传（含 WechatOpenSDK 90208 修复）。  
下一步见 [`app-store-testflight-next.md`](./app-store-testflight-next.md)。

```bash
# 打包 + 自动上传（与向野同一套 ASC_KEY_ID / ASC_ISSUER_ID + ~/.appstoreconnect/private_keys）
make app-ship-ios
# 仅上传已有 IPA
make app-ios-upload
```

或 Xcode：`app/ios/Runner.xcworkspace` → Product → Archive → Distribute App → App Store Connect。

**上传**：默认走 `app/scripts/ios-upload.sh`（`xcrun altool`）。无 API Key 时仍可用 Transporter 拖 `app/build/ios/ipa/*.ipa`。  
上传后 ASC → TestFlight 处理约 5–30 分钟，再加内部测试员。

审核备注可写：登录使用 **Sign in with Apple**；微信登录后续版本提供。

隐私政策 URL（ASC 正式提审必填）：`https://api.birdieai.cn/legal/privacy.html`（仓库 `infra/test/static/legal/privacy.html`，随 CVM nginx 发布）。  
启动图仍是 Flutter 默认占位，建议上架前换成品牌 Launch Image（非阻塞 TestFlight）。

---

## 对照：同公司双 App

| | 向野而生 | 领翼golf |
|--|----------|----------|
| Team | `H5ZY5QNKRW` | 同左 |
| Bundle | `cn.wildism.xiangyeApp` | `cn.birdieai.birdieApp` |
| UL 域名 | `api.wildism.cn` / `www.wildism.cn` | `api.birdieai.cn` |
