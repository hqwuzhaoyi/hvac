# HVAC 三恒系统本地控制

基于 Modbus TCP 协议的暖通空调控制系统，提供 Web 界面进行房间温度、环境监测和控制。

## 功能特性

- **连接管理** - Modbus TCP 连接配置与状态监控
- **环境监测** - 实时温湿度、CO2 浓度数据采集
- **房间控制** - 各房间温度设定、运行模式切换、风速调节
- **系统控制** - 系统启停、定时控制、故障告警

## 技术栈

- 后端：FastAPI + pymodbus + uvicorn
- 前端：React + Vite + Axios

## 快速开始

### 1. 安装依赖

```bash
# 后端依赖
cd hvac-backend
pip install -r requirements.txt

# 前端依赖
cd ../hvac-web
npm install
```

### 2. 启动服务

```bash
# 方式一：使用启动脚本（推荐）
./start.sh

# 方式二：手动启动
# 终端1 - 启动后端
cd hvac-backend
uvicorn hvac_backend.main:app --host 0.0.0.0 --port 8000 --reload

# 终端2 - 启动前端
cd hvac-web
npm run dev
```

### 3. 访问系统

- 前端：http://localhost:5173
- 后端 API：http://localhost:8000
- API 文档：http://localhost:8000/docs

## 配置

修改 `hvac-backend/config.yaml` 配置 Modbus 连接参数：

```yaml
modbus:
  host: "192.0.2.10"  # Modbus 设备 IP
  port: 502                 # Modbus 端口
  slave_id: 1               # 从机 ID
  timeout: 5                # 超时时间(秒)
```

## 项目结构

```
hvac/
├── hvac-backend/          # 后端服务
│   ├── hvac_backend/      # Python 包
│   │   ├── main.py        # FastAPI 应用
│   │   ├── modbus_client.py   # Modbus 客户端
│   │   ├── router.py      # API 路由
│   │   └── state.py       # 应用状态
│   └── config.yaml        # 配置文件
├── hvac-web/              # 前端服务
│   └── src/
│       ├── components/    # React 组件
│       ├── hooks/         # 自定义 Hooks
│       └── services/      # API 服务
├── custom_components/     # Home Assistant 集成
│   └── hvac_modbus/       # Home Assistant 自定义集成
└── start.sh               # 启动脚本
```

## 房间配置

系统支持 4 个房间：
- 客厅 (living_room)
- 主卧 (master_bedroom)
- 次卧 (second_bedroom)
- 书房 (study_room)

## Home Assistant 集成

### 升级前必读

**2.3.0** 在四区目标温度诊断中增加只读镜像值和一致性属性。镜像一致不能证明写入成功或设备已执行。
1152 更名为“四区平均相对湿度”，保持默认关闭和既有实体 ID。轮询、控制及写入范围不变。

**2.2.1** 在 2.2.0 基础上新增温度上下限双层安全护栏（UI 输入框防误触 + 写入层 FC06 硬拦截 + 集成选项可调硬边界）。
**2.2.0** 增加房间显示名、只读候选点、冷媒压差、1048 会话统计和分区回温提示。
这些提示不能判定故障。升级无需修改旧实体 ID 或统计 ID。

2.1.0 停止为九个旧读数供数，1049 移除 `status` 属性。升级前请备份旧组件和看板，
对照[迁移表](docs/registers.md)排查自动化、模板和外部客户端，**先移除引用旧供水读数的看板行**。
若业务依赖实测供水温度，请等独立水温测点确认后再升级。1029 表示处理侧空气温度，
不可当作水温、接入原控制逻辑或沿用旧统计 ID。1062、1066 是设定点，不能替代实测水温。

### 架构说明

集成直接通过 Modbus TCP 协议与 HVAC 设备通信，无需运行独立的后端服务。

```
Home Assistant --> Modbus TCP --> HVAC 设备 (TCP 502)
```

### 安装方式

#### 手动安装

将源码中的 `custom_components/hvac_modbus/` 完整放到 HA 配置目录的
`custom_components/hvac_modbus/`，确认其下直接包含 `manifest.json`、`__init__.py`、
`brand/` 和 `translations/`。升级时先将旧目录备份到组件目录外，避免混用版本。重启 Home Assistant。

#### HACS 自定义仓库（待实装验证）

本项目按 [HACS 集成目录规范](https://www.hacs.xyz/docs/publish/integration/)组织源码，
根目录 `hacs.json` 不随组件手动复制。未使用独立 ZIP 发布模式。
在 HACS 自定义仓库中可按 Integration 类别添加 `https://github.com/hqwuzhaoyi/hvac`。
本地清单版本为 2.3.0，对应发布标签应为 `v2.3.0`。请核对实际提供的版本，未发布的本地候选版无法通过此路径下载。

### 配置集成

1. 进入 **设置** > **设备与服务** > **添加集成**
2. 搜索 "HVAC Modbus"
3. 输入 Modbus 设备连接参数：
   - 主机：请填写实际 Modbus 设备 IP
   - 端口：Modbus 端口（默认 `502`）
   - 从机 ID：Modbus 从机 ID（默认 `1`）
   - 扫描间隔：数据刷新间隔（默认 `30` 秒）
4. 点击提交完成配置

### 按地址组改显示名（可选）

在 **设置 → 设备与服务 → HVAC Modbus → 配置** 中按实温地址核对房间。
1085、1095、1105、1117 的默认名称依次为客厅、主卧、次卧、书房。保留预填值即可。
输入名称会去掉首尾空白，空名和重复名无法保存。保存变更会重载该条目，重置会话统计和回温窗口。
温湿度、露点、设计基准温、恒温器、辐射开关及分区诊断跟随显示名，HA 中单独指定的实体名称优先。

**改显示名不会换线。** 已注册的 entity_id 仍可能拼写旧房间名，手写卡片的 `name`、模板和外部客户端标签也不会跟随。
按[分组地址表](docs/registers.md)核对目标和辐射控制，尤其要逐一检查指向旧房间名的自动化。
不要通过交换 entity_id 来交换分组，这可能影响历史统计和自动化。

### 提供的实体

以下房间名称为历史配置标签，请先核对实际分组。文中的 entity_id 均为示例，
以 HA 实体注册表为准。集成的 unique_id 与看板中使用的 entity_id 用途不同。

#### Climate 恒温器（4 个）

客厅、主卧、次卧、书房各有一个目标温度控制。电源、运行模式和在家模式全系统共享。

#### Sensor 传感器（新装默认启用 51 个）

24 个常规传感器、16 个已核验地址和 11 个派生诊断默认启用，另有 25 个可选读数。已有手动启用或禁用选择保留。寄存器含义与升级注意事项见[点表说明](docs/registers.md)。

- **环境监测**：PM2.5、CO2、室外温度、室外湿度
- **房间传感器**：每个房间的温度、湿度、露点温度、设计基准温
- **系统阈值**：制热送风下限、制冷送风设定、加湿停止上限
- **只读诊断**：空气温湿度、含湿量、饱和温压、分组实温与目标、压差、1048 统计、目标差和回温提示。四区平均相对湿度、阶段原值及候选点可按需启用
- **连接状态**：HVAC 连接状态

#### Switch 开关（8 个）

- 四房辐射开关
- 系统电源
- 在家模式
- 厨卫辐射
- 加湿功能

#### Select 选择器（1个）
- 运行模式（制冷/制热/通风/除湿）

#### Number 数值（3个）
- 新风风速（0-100%，步进 5%）
- 制热供水设定点（寄存器 `1062`，默认 `30.0–40.0°C`，步进 `0.5°C`，采用 `NumberMode.BOX` 输入框防误触）
- 制冷供水设定点（寄存器 `1066`，默认 `15.0–25.0°C`，步进 `0.5°C`，采用 `NumberMode.BOX` 输入框防误触）

### 控制范围与温度护栏（v2.2.1）

温度原生单位为 °C，目标设定步进 `0.5°C`。各房间目标温度独立，**在任一恒温器上选择关闭会关闭系统总电源**。
选择制冷或制热会开启系统电源并设置全局模式。在家和离家预设也作用于整个系统。
运行模式选择器另提供通风和除湿选项。

集成对温度写入启用双层护栏，且可在 **设置 → 设备与服务 → HVAC Modbus → 配置** 中按硬边界微调 6 项上下限（强制校验 `0.5°C` 步进网格对齐与 `下限 < 上限`；旧配置缺省自动回退安全默认值）：

| 控制对象 | 寄存器 | 默认范围 | 硬边界（Options 可调上限） | UI 模式 |
|---|---|---|---|---|
| 制热供水设定点 | `1062` | `30.0–40.0°C` | `25.0–45.0°C` | `NumberMode.BOX` |
| 制冷供水设定点 | `1066` | `15.0–25.0°C` | `12.0–30.0°C` | `NumberMode.BOX` |
| 四房恒温器目标 | `1094 / 1104 / 1113 / 1115` | `16.0–28.0°C` | `10.0–32.0°C` | 恒温器卡片 |

- **双层硬拦截**：实体层（`ServiceValidationError`）与 Modbus 写入层（`write_register` 及各 `set_*` 方法）在发送 `FC06` 前均会拦截超限、`NaN`、`inf` 等非法输入，记录 `WARNING` 日志并零下发。注意 Home Assistant Core 服务层（`number` / `climate` service schema）可能先于集成执行类型检查或范围拦截/限幅；集成层的 `WARNING` 日志与客户端拦截针对实际进入集成并准备下发 Modbus 写操作的请求，无论在哪个层级拦截均保证 0 次 `FC06` 发送。
- **只读回显不截断**：若主机或官方 App 本身存在超限设定值（如 `1062=42.0°C`、`1066=13.0°C`），实体按设备实值原样显示并保持可用。

### Dashboard 配置示例

#### 添加恒温器卡片

```yaml
type: thermostat
entity: climate.hvac_living_room
name: 客厅恒温器
```

#### 添加传感器卡片

```yaml
type: glance
title: 室内环境
entities:
  - entity: sensor.hvac_living_room_temp
    name: 客厅温度
  - entity: sensor.hvac_living_room_humidity
    name: 客厅湿度
  - entity: sensor.hvac_env_indoor_pm25
    name: PM2.5
  - entity: sensor.hvac_env_indoor_co2
    name: CO2
```

#### 添加控制面板

```yaml
type: entities
title: HVAC 控制
entities:
  - entity: switch.hvac_system_power
    name: 系统电源
  - entity: switch.hvac_home_mode
    name: 在家模式
  - entity: select.hvac_run_mode
    name: 运行模式
  - entity: number.hvac_fan_speed
    name: 新风风速
```

### 本地离线测试

从仓库根目录执行以下命令。测试使用合成寄存器和模拟客户端，不连接设备。

```bash
python3 -B -m unittest discover -s tests -v
```

另可在已装 HA Core 2026.12.2 和 pymodbus 的独立环境执行 `python -B tests/ha_offline.py`，
用临时注册表验证配置、重载、用户覆盖与实体身份。测试不能替代实际历史库、HACS 安装和设备兼容性验证。
升级后如找不到旧读数，先核对[停用实体及诊断地址](docs/registers.md)。
在集成的实体列表中显示已禁用项，按需启用诊断。

### 使用示例

#### 自动化示例：离家自动关闭

```yaml
automation:
  - alias: "离家关闭HVAC"
    trigger:
      - platform: state
        entity_id: input_boolean.away_mode
        to: "on"
    action:
      - service: switch.turn_off
        target:
          entity_id: switch.hvac_system_power
```

#### 自动化示例：温度过高告警

```yaml
automation:
  - alias: "客厅温度过高告警"
    trigger:
      - platform: numeric_state
        entity_id: sensor.hvac_living_room_temp
        above: 28
    action:
      - service: notify.mobile_app
        data:
          message: "客厅温度过高"
```

### 故障排查

**问题：实体显示 unavailable**
- 检查 Modbus 设备是否在线
- 检查 Home Assistant 能否访问 Modbus 设备 IP
- 查看 Home Assistant 日志中的错误信息

**问题：控制命令无响应**
- 确认 Modbus 设备连接正常
- 检查寄存器地址是否正确
- 查看 Home Assistant 日志中的 Modbus 错误

**问题：Docker 网络无法连接 Modbus 设备**
- 使用 `--network host` 模式运行容器
- 确保容器和 Modbus 设备在同一局域网
- 检查防火墙设置

**问题：集成找不到**
- 确认 custom_components 目录正确
- 确认目录结构为 `custom_components/hvac_modbus/__init__.py`
- 重启 Home Assistant

**问题：配置时连接失败**
- 确认 Modbus 设备 IP 和端口正确
- 检查防火墙是否阻止连接
- 确保从机 ID 设置正确
- 使用 Modbus 测试工具验证连接
