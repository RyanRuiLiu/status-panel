# NTU 对接协议

> `cas.py` / `payment.py` / `errors.py` / `wecom.py` 实现所依据的外部系统行为事实。
> 学校系统改版时：对照本文档逐条重验，更新本文档，再改代码。

## 1. 认证（CAS 统一身份认证）

| 事实 | 验证 |
| --- | --- |
| 基址 `https://authserver.ntu.edu.cn`，登录页 `/authserver/login?service=<回调>` | GET 200 |
| 回调 `http://pay.ntu.edu.cn/MNetWorkUI/signAuthentication?url=publicPayPro!openUserPayProList.do`；未登录访问 302 至 CAS 登录页（service 合法注册） | 实测 |
| REST `POST /authserver/v1/tickets` → 401 非对外接口——REST 禁用，表单流程唯一 | 实测 |
| 桌面 Firefox UA → 桌面主题；账号密码登录走 `cllt=userNameLogin` | 登录页 HTML + login.js |
| 动态参数 `pwdEncryptSalt`（每次页面加载变化，现场解析）、`execution`、`lt`（此版本空值） | 登录页 HTML |
| 密码加密：明文 = 64 位随机前缀 + 密码；key = salt.trim()（UTF-8 16 字符 → AES-128）；IV = 16 位随机串；AES-CBC + PKCS7，base64 输出；随机字符集 49 字符 `ABCDEFGHJKMNPQRSTWXYZabcdefhijkmnprstwxyz2345678`；盐为空时明文直传 | 学校 encrypt.js 与 Python 双实现同输入字节级比对 |
| 密文落点 `name="password"`（原 `userPassword` 提交前禁用） | login.js:246 |
| userNameLogin 表单字段：`username`、`password`(密文)、`lt`(空)、`execution`、`_eventId=submit`、`cllt=userNameLogin`、`dllt=generalLogin`（桌面主题） | 登录页 HTML + 真实登录 |
| 验证码预检 `GET /authserver/checkNeedCaptcha.htl?username=` → `{"isNeed": bool}` | 实测 |
| 验证码形态：captchaSwitch=1 图片（`getCaptcha.htl`）/ 2 滑块（`toSliderCaptcha.htl`）；触发时程序无法通过，告警人工处理 | 端点实测 |
| 成功判定 = 登录 POST 后最终 URL 为 pay；最终 URL 为 `reAuthLoginView.do` = 需多因子认证；最终 URL 为登录页 = 凭据失败 | 真实登录 + 页面源码 |
| 凭据错误：401 + 页面重渲染，消息在 `#showErrorTip`（"您提供的用户名或者密码有误"） | 真实失败响应 |
| 连续 3 次错误密码后 checkNeedCaptcha 仍 false、正确密码登录正常——锁号阈值按 >3 保守对待 | 主动探测 |
| 登出 `GET /authserver/logout` 销毁服务端 TGT | 端点实测 |
| 密码明文长度 ≤ 32 | login.js |

### 1.1 多因子认证与可信浏览器

| 事实 | 验证 |
| --- | --- |
| 登录前 `POST /authserver/bfp/info`，`bfp=<32 位十六进制>`；服务端写入 `MULTIFACTOR_BROWSER_FINGERPRINT`（domain `authserver.ntu.edu.cn`，path `/`） | 实测 |
| 密码后最终 URL 为 `/authserver/reAuthCheck/reAuthLoginView.do` = 需多因子认证；页面默认 `reAuthType=8`（微信扫码） | 真实登录 |
| 切到短信：`POST /authserver/reAuthCheck/changeReAuthType.do`，`reAuthType=3`，`isMultifactor=true`，`service=<pay service>`；成功响应 `code=1` | 实测 |
| 发码：`POST /authserver/dynamicCode/getDynamicCodeByReauth.do`，`userName=<reAuthUserId>`，`authCodeTypeName=reAuthDynamicCodeType`；响应含 `codeTime`（重发倒计时，单位秒） | 实测 |
| MFA 暂停状态失效时，发码接口返回 `success=false` 且带 `errCode`（例如 `206302` 请求超时重定向） | 实测 |
| 提交验证码并写信任：`POST /authserver/reAuthCheck/reAuthSubmit.do`，`reAuthType=3`、`dynamicCode`、`skipTmpReAuth=true`、`isMultifactor=true`、`service`；成功响应 `reAuth_success` | 真实登录 |
| 信任后用全新客户端与同一指纹再登录：最终 URL 为 pay，无需多因子认证 | 真实登录 |
| 单独调用 `reAuthType=19` 不是信任入口；它对应页面另一提示弹窗 | 页面源码 |

## 2. 查询（MNetWorkUI）

| 事实 | 验证 |
| --- | --- |
| 查询 `POST https://pay.ntu.edu.cn/MNetWorkUI/elecManage!querySydl10304.do`（form-urlencoded） | 端到端真实查询 |
| 请求体 `room_id & loudong_id & xiaoqu_id & factorycode=E017 & sign=<校区拼音>` | 端到端真实查询 |
| 有会话响应 `Content-Type: text/plain` JSON `{"balance": float, "returncode": "SUCCESS"/"ERROR", "returnmsg": str}` | 端到端真实查询 |
| 未登录/过期 302 → `slogin.html`；客户端不跟随重定向，按 `Location` 分类 | 实测 |
| 结账期 302 → `school/ntdx/pages/error/accounting.jsp`；与登录状态无关（闸门在鉴权之前），结账期内 CAS 登录正常 | 匿名/登录态对照探测 |
| 业务错误常态：`returncode=ERROR, returnmsg=连接超时`（学校查表系统超时），属常态业务失败而非故障 | 生产日志实测 |
| 无效房间返回 `{"balance": 0, "returncode": "SUCCESS"}`——API 不区分"不存在"与"真实 0 度"；房间有效性只能由房间树 API 保证 | 主动探测 |
| 业务会话 cookie `JSESSIONID` @ pay 域，path=`/MNetWorkUI` | 真实登录 |
| 校区 sign 映射：`1→qidong`、`2→zhuxiaoqu`、`4→qixiu` | 页面源码 + 真实查询 |
| 楼栋树 `POST /MNetWorkUI/elecManage!querybuildingList10304.do`（`eletype, factorycode, sign`）→ `{buildinglist: [{buildingid, buildingname}]}` | 真实查询 |
| 房间树 `POST /MNetWorkUI/elecManage!queryRoomList10304.do`（`buildingid, schoolid, factorycode, sign`）→ `{roomlist: [{roomid, roomname}]}` | 真实查询 |
| 房间名 = 楼栋前缀 + 房号；列表含非宿舍条目（门卫室、备用间、浴室）——配置房间时按树选择并识别此类条目 | 真实查询 |
| 会话探测 `POST /MNetWorkUI/publicPayPro!checkPayProjectCouldPay.do?payProjectId=<id>` → `SUCCESS / NOLOGIN` | 页面源码 |
| 会话墙：公开 = showPublic / slogin；受保护 = elecdetails* / 查询接口 | 页面实测 |

## 3. 会话模型与登录次数纪律

学校后台记录每次完整登录（提交凭据）事件，高频完整登录 = 风控风险。
会话策略唯一目标：**把完整登录次数压到最低**。

- 双 cookie：`CASTGC`（CAS 层 TGT，authserver 域）+ `JSESSIONID`（业务层，pay 域）
- 平台会话独立于 TGT：logout 销毁 TGT 后 `JSESSIONID` 仍有效
- 轻续期（零登录记录）：CASTGC 有效时重新 GET `login?service=`，CAS 凭 TGT 签发新 ticket 换新 `JSESSIONID`（浏览器 SSO 原生行为，无凭据提交）
- 续期成功判定 = 重定向链出现 `ticket=` 且最终 URL 为 pay；旧 `JSESSIONID` 存在不算成功
- 平台 outLogin 服务端杀会话但客户端 cookie 残留：查询 302 是唯一可靠的过期信号（cookie 存在性不可信）
- 完整登录（产生登录记录）：仅 CASTGC 缺失/失效时；先 `logout` 销毁旧 TGT → captcha 预检 → 表单提交
- 完整登录强制最小间隔节流（防学校故障期登录风暴）
- 查询 302 → 先轻续期 → 失败才完整登录 → 各重试一次，再失败等下轮
- captcha 预检 true = 本轮软失败（告警人工），不硬闯
- cookie jar 进程内存 + `/data/session.json` 持久化（部署/重启后恢复，避免重复完整登录）

## 4. 错误信号 → 异常映射

| 学校侧信号 | 异常 |
| --- | --- |
| 302 → `slogin.html` | `NtuSessionExpiredError` |
| 302 → `accounting.jsp`（结账期，与登录态无关） | `NtuCheckoutError` |
| `returncode != "SUCCESS"` | `NtuQueryError(returnmsg)` |
| 200 且非 JSON | `NtuContractError` |
| `checkNeedCaptcha` isNeed=true | `NtuCaptchaRequiredError` |
| 预检响应 / 登录页动态参数缺失 | `NtuContractError` |
| 凭据错误（401 + `#showErrorTip`） | `NtuAuthError` |
| httpx.HTTPError 全族（连接/超时/重定向环） | `NtuNetworkError` |
| 字段缺失（`returncode` / `balance` / `buildinglist` 等） | 原生 KeyError（= 改版信号） |

## 5. 企微群机器人 webhook

| 事实 | 出处 |
| --- | --- |
| `POST https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=<KEY>`，成功 = `{"errcode": 0, "errmsg": "ok"}` | 腾讯官方文档 |
| 限频 20 条/分钟/机器人 | 官方文档 |
| 本项目使用 `template_card/text_notice`：`card_type` 必填、`main_title` 为对象 `{title, desc}`、`source.desc_color` 0灰/1黑/2红/3绿、`horizontal_content_list` ≤6、`card_action` 必填（type=1 时 url 必填） | 官方文档 + 真实发送实测 |
