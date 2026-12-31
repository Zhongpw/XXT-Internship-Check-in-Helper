# XXT Internship Check-in Helper（学习通实习打卡助手）

> 本项目基于开源学习通实习打卡脚本（上游 WAADRI/ChaoXingshixidaka）进行桌面化与模块化重构。
> **仅供技术学习与交流使用。** 自动/模拟定位打卡可能违反学校实习管理规定，并可能触发学习通风控（验证码、限制登录或封号）。使用者需自行承担相应后果。

## 1. 项目简介

本项目将原本单一的命令行打卡脚本重构为 **Windows 桌面软件（GUI）+ 后台静默定时程序 + 保留命令行菜单** 的多入口工具：

- **核心模块层（`core/`）**：统一封装登录认证、HTTP 请求、计划解析、打卡提交、配置读写、路径管理、日志与只读连接诊断。
- **桌面界面层（`gui/`）**：基于 PyQt5 的图形界面，负责参数填写、计划选择、高德选址、测试连接与手动打卡；耗时网络操作放在后台线程（`QThread`）执行，不阻塞界面。
- **双可执行文件打包**：通过 PyInstaller 分别构建带界面的 `打卡助手.exe` 和不依赖 Qt 的轻量 `后台打卡.exe`，便于配合 Windows 任务计划程序定时运行。

> 兼容性说明：不同学校的实习系统接口与规则存在差异。本项目当前仅针对**新版实习系统（含 `isontimesign=false` 的 `addclockinOnceInDay` 模式）**在个别学校做过真实日志核对，不保证适用于所有学校。

## 2. 功能说明

- **桌面配置管理**：可视化编辑账号、密码、学校 ID（`schoolid`）、打卡地址、经纬度、备注、图片列表、`planId`、高德 Key、默认打卡类型；保存时校验必填项，保留未识别的扩展配置键。
- **计划拉取与选择**：登录后在线拉取实习计划列表并弹窗选择；`planId` 留空时自动选择“唯一进行中”的计划。
- **高德 POI 选址**：配置高德 Web 服务 Key 后支持按关键词和城市搜索地点，选中结果自动回填详细地址和经纬度（`经度,纬度`）；未配置 Key 时可手动填写坐标。
- **只读连接诊断**：一键检查登录状态、计划列表、打卡配置、今日打卡状态，不要求先填打卡地址，不提交任何打卡数据。另有只读脚本 `tools/inspect_plan.py`，可打印计划详情 / 打卡配置 / 今日记录的字段结构（脱敏）以及提交参数来源核对结果，用于提交被拒时对照排查。
- **手动打卡与图片上传**：支持手动触发上班打卡（`type=0`）或下班打卡（`type=1`），提交前有二次确认；支持上传打卡佐证图片到 `pictureAry`。
- **新版提交参数对齐官方客户端（2026-12-29，依据安卓模拟器抓包）**：
  - 提交前先读取打卡页面 `GET /internship/clockin-user/app/stu-clockin/{planId}`，从页面内联数据中提取 `salt` 与 `addrId`；任一项缺失或页面读取失败时**直接中止，不发出提交**，日志中的 `salt` 只保留首尾几位。
  - 提交 URL 在 `addclockinOnceInDay/{cxid}` 之后携带查询参数 `salt`、`inir`（到打卡地点的距离超出 `allowOffset` 时为 1，否则为 0）、`geolocation`（配置坐标）、`changeLocation`（空）、`addrId`，与官方页面脚本一致；缺这些参数时服务端返回 `HTTP 400 无权限`。
  - 表单补齐 `isOnTimeSign`、`cfaid`、`mockData`；`workStart` / `workEnd` 取页面打卡地址记录（依次回退到今日记录、计划详情）；`offset` 为配置坐标到打卡地点的球面距离（整数米，无法计算时为 0，不再出现 `NaN`）；`shouldSignAddress` 取页面打卡地址所在城市；`geolocation` / `changeLocation` 不再重复放入表单。
  - 请求头增加 `Referer`、`Origin`、`X-Requested-With`、`Accept`。
  - 备注与图片在打卡成功后单独提交到 `addclockinOnceInDay-remark`（两者都为空时不发送）；该请求失败只记录告警并附在结果消息中，不改变“打卡已成功”的结论。
- **打卡幂等与状态识别**：
  - 分别识别上班状态（`sclockinStatus` / `sclockinTime`）和下班状态（`eclockinStatus` / `eclockinTime`）；对应班次已打卡时**直接提示已打卡时间，不发出任何打卡 POST 请求**。
  - 服务端返回 `errorMsg="未签到"` 时视为正常待打卡状态继续组包，不再误判为失败。
  - 已核实提交 URL 中的 `cxid` 即学生本人的超星用户 `uid`（可从计划列表 `uid` 或详情接口 `uid` 获取），不依赖今日打卡记录是否存在；`pcid` 取自打卡配置接口 `dgsxpc.data.id`。
- **提交结果三态判定与防误回退**：
  - 成功：`2xx` 且业务返回成功；
  - 明确失败：HTTP 非 2xx（自动提取响应体 `errorMsg`，如 `HTTP 400：无权限`）等，**HTTP 非 2xx 不再回退旧版链路**；
  - 无法确认（`unconfirmed`）：提交请求超时或网络异常时保守标记为“无法确认结果”，提示人工核对，**绝不回退到旧版接口重复提交**。
- **后台静默打卡**：无控制台窗口运行（打包后），随机延迟 0–180 秒降低机器特征；成功或“今日已打卡”完全静默退出，失败时弹 Windows 消息框并写入 `logs/last_error.txt` 供 GUI 下次启动展示。
- **日志管理**：按日期写入 `logs/checkin_YYYY-MM-DD.log`，自动清理 30 天前旧日志；GUI 支持查看日志、查看/清除 `last_error.txt`、打开日志目录，并对日志中的密码做脱敏。

## 3. 环境要求

- **操作系统**：Windows 10 / 11（静默失败弹窗、路径与打包脚本均面向 Windows）。
- **Python 版本**：建议 **Python 3.12**（已在 3.12 完成全部功能与 36 项单元测试验证；核心非 GUI 逻辑在 3.13 亦可运行，但 GUI 需自行安装兼容的 PyQt5）。
- **依赖版本（重要）**：
  - 必须锁定使用 `PyQt5==5.15.10` + `PyQt5-sip==12.13.0` + `PyQt5-Qt5==5.15.2`。
  - **切勿安装 `PyQt5 5.15.12` + `PyQt5-sip 12.20.x`**：实测该组合在 Windows 上初始化 `QApplication` 时随机发生访问冲突（`0xC0000005`）或弹出 `no Qt platform plugin could be initialized` 后崩溃（`0xC0000409`），导致界面完全打不开。
  - 打包需要 `pyinstaller`（已在 `requirements.txt` 中列出）。
- **可选外部服务**：高德开放平台「Web 服务」类型的 API Key（仅用于 GUI 内 POI 搜索选址，不需要可不填）。

## 4. 安装与运行步骤

### 4.1 获取源码并准备环境

```powershell
git clone https://github.com/Zhongpw/XXT-Internship-Check-in-Helper.git
cd XXT-Internship-Check-in-Helper

# 推荐创建独立环境（任选一种）
python -m venv .venv
.venv\Scripts\Activate.ps1
# 或者使用 conda：conda create -n xxt python=3.12 -y && conda activate xxt

pip install -r requirements.txt
```

### 4.2 运行桌面 GUI（推荐）

```powershell
python main.py
```

首次启动后：
1. 在「账号与打卡参数」页填写手机号/学号、密码（学号登录需填 `schoolid`）。
2. 在「打卡地点」页手动填写地址与经纬度，或填写高德 Key 后搜索选址。
3. 点击「保存配置」，配置会写入 `config/config.json`。
4. 可点击「测试连接」做只读诊断，或点击「拉取计划列表」选择目标实习计划。

也可以手动创建配置文件：复制 `config/config.example.json` 为 `config/config.json` 后编辑（`config.json` 已在 `.gitignore` 中忽略，不会被 Git 跟踪）。

### 4.3 运行后台静默打卡（源码方式）

```powershell
# 上班打卡
python silent_main.py --type 0

# 下班打卡
python silent_main.py --type 1
```

> 注意：`--type` 不传时读取配置中的 `clockin_type_default`（`"0"`=上班，`"1"`=下班，默认 `"0"`）；该值不是 `"0"`/`"1"` 时程序会在登录前报配置错误并退出（退出码 2）。

### 4.4 运行传统命令行菜单

```powershell
python 学习通实习打卡签到.py
```

提供手动打卡、修改配置、上传图片等文本菜单（多实习计划下的计划选择存在已知缺陷，建议改用 GUI 或指定 `planId`）。

### 4.5 打包为 EXE

先激活已安装全部依赖的环境（例如 `conda activate xxt`，确保 `pyinstaller` 命令可用），然后双击或在终端运行：

```bat
build_all.bat
```

- 产物位于 `dist/` 目录：
  - `dist/打卡助手.exe`（PyQt5 桌面端，约 40 MB）
  - `dist/后台打卡.exe`（静默端，约 12 MB，不含 PyQt5/tkinter）
- `build_all.bat` 会在构建后自动初始化 `dist\config\`（复制示例配置；不存在 `config.json` 时生成一份字段全空、不含任何凭据的默认配置），分发时只需让使用者首次用 `打卡助手.exe` 填写并保存即可，见下文说明。
- 打包后的程序读取的是 **exe 同级目录** 下的 `config/config.json` 和 `logs/`，不是源码目录的配置（与启动时的工作目录无关，已用 `Start-Process -WorkingDirectory C:\` 验证）。首次直接双击 `后台打卡.exe` 若提示"配置缺失"，可先用同目录下的 `打卡助手.exe` 填写并保存配置（注意源码运行与 exe 运行的配置目录不共享，也可手动放置 `config/config.json`）。
- **必须在已激活的环境中打包**（`conda activate xxt` 后再运行 `build_all.bat`）。若直接用 conda 环境内的 python 调 PyInstaller 而未激活，`_ctypes` 所需的 `ffi-8.dll`（位于环境的 `Library\bin`）不会被收集，exe 启动即报 `Unhandled exception in script … DLL load failed while importing _ctypes`。打包后请至少做一次启动冒烟（见 7.1）。
- `build_all.bat` 会初始化 `dist\config\`：复制 `config.example.json`，并在 **不存在** `config.json` 时生成一份字段全空的默认配置（不含任何凭据，`secret_store` 为默认的 `dpapi`；已存在的 `dist\config\config.json` 不会被覆盖）。后台 exe 读到空配置会提示"配置缺失"，不会拿占位文字去登录。

#### 首次配置与 `secret_store` 的选择

1. 启动 `dist\打卡助手.exe` 填写账号、密码、地址、经纬度并点"保存配置"。
2. 默认方案 `dpapi`（Windows 账户绑定的系统加密）在大多数电脑上可直接保存。
3. 若这台电脑拒绝了 DPAPI（保存时报 `Win32 错误码 87`），程序会弹窗询问是否改用 `keyfile` 方案：
   - 选"是"：以随机密钥文件加密保存（密钥位于 `%LOCALAPPDATA%\XXT-CheckinHelper\secret.key`），密码仍是密文，不会以明文落盘；
   - 选"否"：本次不保存，表单里填写的内容会保留，可稍后处理。
   也可以提前手动把 `config.json` 中的 `"secret_store"` 设为 `"keyfile"`（或保持 `"dpapi"`），字段说明见 5.1。两种方案都不会静默降级为明文保存。

## 5. 使用说明

### 5.1 配置字段说明（`config/config.json`）

| 字段 | 是否必填 | 默认值 | 说明 |
|---|---|---|---|
| `username` | 是 | `""` | 学习通登录账号（手机号或学号） |
| `password` | 是 | `""` | 登录密码。落盘时加密保存（方案见 `secret_store`），界面上仍以明文填写 |
| `schoolid` | 学号登录时必填 | `""` | 学校 ID（`fid`）；纯手机号登录可留空 |
| `address` | 是 | `""` | 打卡详细地址文字 |
| `location` | 是 | `""` | 打卡经纬度，格式为 `经度,纬度`（如 `113.264385,23.129112`），顺序不可颠倒 |
| `remark` | 否 | `""` | 打卡备注/特殊原因说明 |
| `pictureAry` | 否 | `[]` | 已上传图片的 objectid 数组（JSON 数组或逗号分隔字符串），也可在 GUI 中上传添加 |
| `planId` | 否 | `""` | 指定实习计划 ID；留空且只有一个进行中计划时自动选择，多个进行中计划时需指定 |
| `amap_key` | 否 | `""` | 高德 Web 服务 API Key，用于 POI 选址 |
| `bark_url` | 否 | `""` | Bark 推送链接（形如 `https://api.day.app/<device_key>`，兼容自建服务器 `http://` / `https://` 及子路径部署）；可直接粘贴 Bark App 完整链接，保存时自动去掉首尾空白、`?` 查询参数与末尾 `/title/body` 推送参数后缀，并保留自建子路径完整前缀（如 `/bark/key2` 不会被截断）；填写后打卡成功、已打卡或异常时推送到 iPhone，留空不推送。落盘时加密保存，方案见 `secret_store` |
| `clockin_type_default` | 否 | `"0"` | 静默模式（`后台打卡.exe` / `silent_main.py`）不传 `--type` 时使用的默认打卡类型（`"0"`=上班，`"1"`=下班）；命令行显式传入 `--type` 时以命令行为准 |
| `legacy_fallback` | 否 | `false` | 新版提交业务失败后是否回退旧版 1/2 链路。**默认关闭**；仅在确认学校仍使用旧版实习系统时设为 `true` |
| `secret_store` | 否 | `"dpapi"` | `password` / `amap_key` / `bark_url` 的落盘加密方案。`"dpapi"`：Windows DPAPI（密文前缀 `dpapi:`，只能由加密时的 Windows 账户解密）；`"keyfile"`：使用 `%LOCALAPPDATA%\XXT-CheckinHelper\secret.key` 中的随机密钥加密（密文前缀 `keyfile:`）。该文件在首次保存时自动生成，**不要删除或提交到 Git**；删除后旧的 `keyfile:` 密文无法恢复，只能重新填写密码。其它取值会导致配置加载失败，不会回退为明文。两种密文可互相读取，切换方案后会在下次加载时自动重新加密 |

### 5.2 GUI 操作说明

- **顶部按钮**：
  - `保存配置`：校验并写入 `config/config.json`。
  - `测试连接`：只读诊断，不提交打卡，不强制要求填写地址。
  - `上班打卡` / `下班打卡`：**会向服务器真实提交考勤**。若系统检测到对应班次今日已打卡，会直接弹窗提示打卡时间，不会重复提交。
  - `放弃未保存修改并重新加载`：从磁盘重新读取配置。
- **账号与打卡参数页**：编辑账号密码、地址坐标、`planId`（或在线拉取选择）、备注、`pictureAry`（支持 JSON 数组或逗号分隔）以及上传本地图片。下方「Bark 推送（可选）」栏目可填写 Bark App 复制的推送链接（`bark_url`），随「保存配置」保存（自动去首尾空白与末尾斜杠，非 `http://` / `https://` 会提示错误），随「放弃未保存修改并重新加载」回填；留空则完全不推送，不影响打卡。
- **打卡地点与高德选址页**：填写高德 Key 后输入关键词与城市搜索 POI，在结果列表中双击即可回填地址和经纬度。
- **运行日志与错误页**：查看实时运行日志、刷新今日日志文件、查看或清除静默程序留下的 `logs/last_error.txt`、打开日志目录。
- 后台任务执行期间操作按钮会暂时禁用，且窗口不可直接关闭，需等待任务结束后关闭。

### 5.3 静默模式退出码与日志

`后台打卡.exe` / `silent_main.py` 退出码定义：

| 退出码 | 含义 |
|---|---|
| `0` | 打卡成功，或检测到对应班次今日已打卡（本地幂等跳过，视为正常） |
| `1` | 打卡失败或提交后无法确认结果（弹窗提醒，写 `logs/last_error.txt`） |
| `2` | 配置目录不可写或必填配置缺失（弹窗提醒） |
| `3` | 登录失败（弹窗提醒，写 `logs/last_error.txt`） |

> 未捕获的异常由 `silent_main.py` 的全局兜底处理：写出脱敏后的日志与 `logs/last_error.txt`、弹出失败提示并返回退出码 `1`，不会无提示地异常退出。

### 5.4 配合 Windows 任务计划程序定时打卡

1. 打开「任务计划程序」→「创建任务」（不要选“创建基本任务”，以便配置更多选项）。
2. 「常规」页：填写名称（如“实习上班打卡”），勾选 **“只在用户登录时运行”**（否则 Windows 消息框可能弹不出来）。
3. 「触发器」页：新建每天触发时间（如 `07:25`、`17:05`）。
4. 「操作」页 → 新建：
   - 程序或脚本：填写 `后台打卡.exe` 的**完整绝对路径**。
   - 添加参数（可选）：上班填 `--type 0`，下班任务另建一条并填 `--type 1`。
   - 起始于（可选）：填写 `后台打卡.exe` 所在文件夹的完整路径。
5. 保存后先右键“运行”测试一次（在已打卡时段测试可验证幂等逻辑，不会重复打卡）。

## 6. 注意事项

1. **账号与数据安全**：
   - `password`、`amap_key`、`bark_url` 以密文保存在本地 `config/config.json`（方案由 `secret_store` 决定，默认 Windows DPAPI），旧版明文配置在首次加载时自动迁移为密文。DPAPI 密文与当前 Windows 账户绑定：换账户 / 换电脑后无法解密，程序会提示"无法解密……请重新填写并保存"，重新保存即可。
   - `secret_store: "keyfile"` 的密钥文件位于 `%LOCALAPPDATA%\XXT-CheckinHelper\secret.key`（用户目录，不随项目一起拷贝）。它能防止配置文件被单独拷走或误提交后泄露密码；但拿到该 Windows 账户权限的人可以同时拿到密钥和密文，防护弱于 DPAPI。密钥文件缺失或损坏时程序会给出明确错误并拒绝解密，不会回退为明文。
   - 任务计划程序必须以**加密时同一个 Windows 账户**运行 `后台打卡.exe`（建议勾选"只在用户登录时运行"），否则 DPAPI 无法解密；`keyfile` 方案同样依赖 `%LOCALAPPDATA%` 位于该账户目录下。
   - 配置仍含账号、学校、地址与经纬度等个人信息，请勿把该文件发给他人或提交到 Git。仓库已将其加入 `.gitignore`，请勿使用 `git add -f` 强制添加。
   - Bark 链接（`bark_url`）含设备密钥，任何人拿到链接都能向你手机推送通知，**请勿分享**；程序日志中只会记录形如 `https://api.day.app/***abcd` 的掩码形式。推送请求短超时、最多重试一次，失败只记 WARNING 日志，不会影响打卡结果、退出码或弹窗；推送内容不包含密码、经纬度、详细地址或账号。
   - GUI 手动打卡与后台静默打卡同时运行时，由 `logs/checkin.lock` 文件锁互斥，后到的一方会提示"另一进程正在打卡"并跳过提交；进程异常退出残留的锁超过 15 分钟会被自动清理。
   - `logs/` 下的日志会记录考勤时间、地点和原始接口响应，包含个人敏感信息；对外分享日志或截图前请先脱敏。
   - 登录参数已改为 URL 编码传输，密码含 `&`、`+`、`=`、`#`、`%` 等特殊字符时可正常登录（见第 8 节第 2 项）。
2. **真实考勤与幂等边界**：
   - 幂等判断依赖接口返回的 `sclockinStatus` / `eclockinStatus` 字段。若查询今日状态接口失败（网络异常、非预期返回等），程序会**宁可停止也不盲目提交**。
   - 未打卡日提交时表单中的每日记录 `id` 为空字符串（符合新建记录逻辑），但该分支**尚未在真实“未打卡日”用脚本完成过首卡端到端验证**；首次在正式日使用前，建议在学习通官方 App 确认规则并关注首次运行日志。
   - 页面回退链（旧版 1 / 旧版 2）主要面向旧版实习系统，且**默认关闭**（需在配置中显式设置 `"legacy_fallback": true`）。新版系统的业务失败不应依赖旧版回退。
3. **静默模式随机延迟**：`silent_main` 在打卡前会随机睡眠 0–180 秒。即使当天已打卡，目前也会先等待这段随机时间再执行幂等检查，属正常现象。
4. **合规与平台风控**：本项目使用固定的移动端 UA 模拟客户端请求，可能因平台升级接口、强制验证码或设备校验而失效；请合理设置打卡频率，勿短时间内高频手动重试。

## 7. 测试

项目包含纯逻辑测试、结果判定测试以及基于 `QThread` / 离屏控件的 GUI 测试，全部使用 mock 数据与临时目录，不访问真实接口、不读取真实 `config/config.json`。

```powershell
# 运行全部可运行的测试（未装 PyQt5 的环境会自动跳过 GUI 控件测试）
python -m unittest discover -s tests -v

# 若希望在无 PyQt5 环境下也强制执行核心逻辑测试，或想单独跑 GUI 控件测试（需先装好锁定的 PyQt5）：
$env:RUN_QT_WIDGET_TESTS="1"
$env:QT_QPA_PLATFORM="offscreen"
python -m unittest tests.test_gui -v
```

### 7.1 待人工实测项（单测已覆盖逻辑，以下为需要在真实环境抽检的动作）

- [ ] **图片上传（成功路径）**：GUI 选择一张 jpg/png 上传，应提示"上传成功"并得到图片 ID，日志无异常；同一张图重复上传应得到新的 ID（上传为写操作，程序不会在超时后自动重试）。
- [ ] **图片上传（断网提示）**：断开网络后上传，应提示"上传请求网络异常（ConnectionError / ReadTimeout）"，不应出现完整 URL 或堆栈。
- [ ] **高德 POI 搜索**：填写高德 Key 后搜索地点，应返回候选列表并自动填入地址与经纬度。
- [ ] **高德错误 Key 的日志脱敏**：故意填错 Key 再搜索，界面提示无结果，`logs/checkin_*.log` 中应出现 `[amap] ... WARNING`，且日志里不含高德 Key。
- [ ] **打包后 exe 在非当前目录运行**：用任务计划程序（或 `Start-Process -WorkingDirectory C:\`）启动 `dist\后台打卡.exe --type 0`，应能读取 exe 同目录 `config/config.json`（`secret_store=keyfile` 时密钥文件位于 `%LOCALAPPDATA%\XXT-CheckinHelper`），不依赖工作目录。
- [ ] **旧版链路（仅学校仍使用旧版实习系统时）**：显式设置 `"legacy_fallback": true` 后，旧版 2 遍历站点时 `wfwfid` 只写入独立 session，主 session 不受影响；提交后被重定向应提示"无法确认打卡结果，请手动核对今日记录"。
- [ ] **新版提交携带 `salt` / `addrId` 后的首次真实打卡（`addclockinOnceInDay`，修复于 2026-12-29）**：在未打卡日触发上班打卡，日志应依次出现 `[新版] 打卡页面参数：salt=…`、`提交上班打卡 → POST …/addclockinOnceInDay/***XXXX（查询参数：salt=已携带…）`、`提交返回（HTTP 200…）：result=0`，随后今日记录中 `sclockinStatus=1`。配置了备注或图片时，还应出现 `打卡成功，单独提交备注/图片` 且界面最终仍提示打卡成功。

### 7.2 已知限制与后续待办（待后续处理）

以下事项不影响当前版本运行，但尚未闭环，记录在此供后续处理：

- **`secret.key` 需自行离线备份**（仅 `keyfile` 方案涉及）：密钥文件位于 `%LOCALAPPDATA%\XXT-CheckinHelper\secret.key`，不会随项目或 `dist\` 一起备份。删除该文件、重装系统或更换账户后，已有的 `keyfile:` 密文无法恢复，只能重新填写密码并保存（会生成新密钥）。清理 `dist\` 之前也请先备份 `dist\config\config.json`。
- **待真实环境实测的项（见 7.1）**：图片上传成功与断网提示；高德 POI 搜索与错误 Key 的日志脱敏；旧版链路的 session 隔离与提交后重定向处理；新版提交携带 `salt` 后的首次真实打卡。单测已覆盖对应逻辑，但尚未在真实接口上抽检。
- **~~新版提交返回 `HTTP 400：无权限` 待定位~~ —— 已定位并修复，待真实打卡验证（2026-12-29）**：2026-12-26 至 12-29 的日志中，工具的新版提交共 7 次全部被服务端以 `HTTP 400`、`errorMsg="无权限"` 拒绝，而登录、计划查询与幂等检查均正常。通过安卓模拟器抓取官方客户端的成功请求确认：官方提交 `addclockinOnceInDay/{cxid}` 时在 URL 查询串携带 `salt`（来自打卡页面内联数据）、`inir`、`geolocation`、`changeLocation`、`addrId`，旧版脚本一个都没带，服务端因此拒绝。现已按官方请求补齐（见第 2 节），离线单测与抓包页面解析核对通过，**尚未经过真实打卡验证**，验证方法见 7.1。若仍返回 `无权限`，下一步排查方向是官方会话中由 OAuth 单点登录产生的额外 Cookie。
- **自动化打卡的账号与接口风险**：模拟定位打卡可能触发平台风控或账号限制，请自行评估使用；学习通接口字段或流程变更会导致打卡失败，需要按 `logs/` 中的记录调整 `core/` 代码。

## 8. 已知问题 / 待办事项

以下问题截至当前版本仍未完全修复，按影响程度排序（括号内为影响与临时规避办法）：

### 高优先级（影响安全或定时任务正确性）

0. **~~本机 DPAPI 对 Python 进程返回 Win32 错误码 87（`core/secrets.py`）~~ —— 已修复（历史结论有误）**
   - 根因：旧代码调用 `CryptProtectData` / `CryptUnprotectData` 时参数顺序错位，把输出缓冲区指针 `pDataOut` 传成了 `None`，系统因此返回 87（参数无效）。当时 `tools/dpapi_diagnose.py` 存在同样的调用错误，所以"各种写法均返回 87、仅 Python 被系统拒绝"的早期结论不成立，并非系统策略限制。
   - 修复：按 Win32 签名传入 `pDataIn, szDataDescr, pOptionalEntropy, pvReserved, pPromptStruct, dwFlags, pDataOut`，并区分两个函数第二个参数的类型。修复后运行 `python tools\dpapi_diagnose.py`，本机 `CryptProtectData` 全部成功（`GetLastError=0`）。
   - 现状：默认方案 `secret_store: "dpapi"` 在本机可用；已经用 `keyfile` 保存的配置可以继续使用，把 `secret_store` 改回 `"dpapi"` 后在 GUI 重新保存即会自动重新加密。遇到错误 87 时程序仍会提示并拒绝明文落盘（可按提示切换 `keyfile`），不会静默降级。

1. **~~POST 写请求超时仍会自动重试最多 3 次（`core/net.py`）~~ —— 已修复**
   - 现状：三个打卡提交点（新版 / 旧版 1 / 旧版 2）均传入 `retry_on_timeout=False`，超时或连接异常时只发一次请求，结果标记为 `unconfirmed` 交由人工核对。读接口（GET）仍保留 3 次重试。
2. **~~登录参数未 URL 编码，且登录异常时静默模式日志/`last_error.txt` 可能泄露明文密码~~ —— 已修复**
   - 现状：登录改为 `params=` 交由 requests 编码；登录网络异常只返回异常类型名（不含 URL）；`redact_secret` 下沉到 `core/redact.py`，GUI、静默模式、CLI 三个入口写日志 / `last_error.txt` / 弹窗前统一脱敏。
   - 注意：密码仍以查询参数形式发送（由服务端登录接口决定，已编码）；落盘加密方式见 5.1 的 `secret_store`。
3. **~~静默模式未读取 `clockin_type_default` 配置（`silent_main.py`）~~ —— 已修复**
   - 现状：不传 `--type` 时读取配置中的 `clockin_type_default`，取值不是 `"0"`/`"1"` 时在登录前报配置错误并返回退出码 2。注意：下班定时任务若既不传 `--type 1`、配置默认值又是 `"0"`，仍会按上班班次执行，请二选一明确设置。
4. **~~接口返回非 JSON 时缺少全局容错，静默模式异常退出无通知（`core/clockin.py`、`core/diagnostics.py`、`silent_main.py`）~~ —— 已修复**
   - 现状：非 JSON 响应按失败/无法确认处理并记录截断后的摘要；`silent_main.py` 有全局异常兜底，未预期异常会写出脱敏日志与 `logs/last_error.txt`、弹出提示并返回退出码 1。
5. **未打卡日“首次真实打卡”链路尚未端到端实测，部分成功判定规则未经真实报文验证（`core/clockin.py`）**
   - 现状：新版提交已按抓包结果补齐 `salt` / `addrId` 等查询参数并与官方表单对齐（`HTTP 400 无权限` 的根因，见 7.2），页面解析与组包逻辑有离线单测覆盖；但 `id=""` 空记录 ID 提交、旧版 `saveSign` / `addclockin2` 返回格式统一按 `result==0` 判成功等规则，仍仅经过离线 mock 验证。
   - **影响**：真实首卡可能出现参数被拒，或因旧版成功报文字段不同被误判为 `unconfirmed`（弹窗提示人工核对）。需在下一次真实未打卡时段观察日志后微调。

### 中优先级（功能缺陷与逻辑不一致）

6. **~~HTTP 200 但业务失败（如“不在签到范围”）仍会回退旧版链路~~ —— 已改为默认关闭**
   - 现状：回退由 `legacy_fallback` 控制，默认 `false`，新版业务失败后直接返回新版结果。仅在显式设为 `true` 时才会回退，且旧版 1 使用页面抓取地址而非用户配置地址的问题依然存在（见 `core/clockin.py` `_old_clockin1`）。
7. **旧版命令行菜单的多计划选择逻辑失效（`学习通实习打卡签到.py`）**
   - 现状：多个进行中计划时函数提前 `return` 进入不了手动编号选择（死代码）；即便走到手动选择，所选计划也未写入传给 `clockin_main` 的 `planId`。
   - **影响**：账号下有多个实习计划时，CLI 菜单无法正确切换计划，可能按错误计划打卡。临时规避：在 GUI 中选好计划保存 `planId`。
8. **连接诊断忽略 GUI 中选择的 `planId`（`core/diagnostics.py`）**
   - 现状：“测试连接”固定取计划列表中的第一个计划做记录与配置检查，且一次诊断会重复拉取约 3 次计划列表。
   - **影响**：多计划用户看到的诊断结果可能对应另一个实习计划；接口请求数偏多。
9. **旧版 2 多站点循环在首个站点失败即提前终止（`core/clockin.py`）**
   - **影响**：拥有多个实习站点/单位的用户在回退到旧版 2 时，第一个站点提交失败后不会继续尝试后续站点。
10. **配置校验与损坏提示不完善（`core/config.py`）—— 部分修复**
    - 已修复：静默模式与 GUI 共用 `normalize_location` 校验经纬度；配置文件 JSON 损坏时写入日志并由 `load_config_ex` 返回可读错误（含行列号），GUI 启动和重新加载时会弹窗提示，不再 `print`；保存采用"写临时文件 + 原子替换"；密码与高德 Key 按 `secret_store` 方案（默认 DPAPI）加密落盘。
    - 仍存在：`DEFAULT_CONFIG.copy()` 为浅拷贝（`pictureAry` 列表在多实例间共享，当前无实际影响）。

### 低优先级（交付体验与性能优化）

11. **静默模式随机延迟在幂等检查之前执行（`silent_main.py`）**
    - **影响**：当天已打卡无需提交时，也会白等最长 3 分钟的随机延迟才退出（不影响正确性，仅拉长运行时间）。
12. **打包脚本与发布产物不完整（`build_all.bat`、`README` 分发说明）**
    - 现状：`build_all.bat` 已会在构建后初始化 `dist\config\`（见 4.5），但脚本不会自动激活 conda 环境，未激活时 `where pyinstaller` 检查会直接失败；在未激活环境调用 conda 的 `pyinstaller` 时会出现 `ffi-8.dll`、`libbz2.dll` 等 DLL 搜索警告。
    - **影响**：直接复制 `dist/*.exe` 给用户后首次运行提示缺配置，需要手工补建目录和配置文件；跨机器（无 Python/conda 环境电脑）分发尚未完成干净机器验证。
