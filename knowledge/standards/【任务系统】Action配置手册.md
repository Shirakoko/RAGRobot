# 【任务系统】Action 配置手册

## Action 类型说明

任务的 Step 下挂载四类 Action，各类作用如下：

| 类型 | 字段名 | 说明 |
|------|--------|------|
| 普通行为 | action | Step 的主要执行内容，可同时挂多个，全部完成后触发 PostAction |
| 后处理行为 | postaction | 所有 Action 完成后紧接着执行的副作用（如下发道具、播放演出）|
| 失败条件 | failaction | 等价于"中断条件"，满足时视为该 Step 失败，触发 PostFail |
| 失败后处理 | postfail | FailAction 触发后执行的副作用 |

## 执行流程

```
Step 开始
  → 启动所有 Action
  → 若任意 FailAction 满足 → 执行 PostFail → 按配置回滚 / 推进
  → 所有 Action 完成 → 执行 PostAction
  → Step 完成 → 推进到下一个 Step
  → 若无后续 Step → Task 完成
```

- 同一 Step 内多个 Action 并发执行，全部完成才进入 PostAction 阶段。
- FailAction 一旦满足立即中断当前 Step，不等待其他 Action。
- PostAction / PostFail 也可以用来触发副作用（下发奖励、播放剧情等），执行完成后才推进。

---

## 客户端 Action 表

客户端 Action 由 `ActionID` 标识，配置在任务编辑器中。口语中常说的**"客户端行为 X"**即指 ActionID = X 的客户端 Action。

**列说明**

- `Action` / `Post` / `Fail`：该 ActionID 分别能否用作对应类型（✓ 可用 / — 不可用）
- `存档`：能否对该 Action 配存档
- `排队`：是否自动排队（用玩法启动器串，能按顺序配在同一 Step 里）
- `Tick`：`Start后Tick` = 启动后每帧/周期检测；`无Tick` = 只在特定事件触发时完成

### 基础交互与移动

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 1 | 玩家抵达固定位置一定范围内时完成 | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_PlayerArrivePosition` | 目标位置（x,y,z）；检测范围（可选，默认 300） |
| 14 | 玩家离开固定位置一定范围内时完成 | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_PlayerExitPosition` | 目标位置；检测范围（可选） |
| 1018 | 矩形踩点 | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_PlayerArrivePosition_Rect` | 目标位置；旋转角度；矩形尺寸（XYZ） |
| 10 | Start 时强制移动玩家位置 | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_MovePlayerPosition` | 目标位置；旋转角度 |
| 1017 | 远距离传送（带黑屏，走系统控制器） | ✓ | ✓ | ✓ | — | 是 | `lt_Common_TaskSystem_Action_TransmitToPosition` | 目标位置；旋转角度 |

### 等待与计时

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 13 | Start 时啥也不做，等一定时间后完成（最低 0.5s，默认 1s，最大 30s） | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_EmptyAction` | 等待时间（秒） |
| 27 | 空 Action（立即完成） | ✓ | ✓ | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_EmptyActionFast` | — |
| 1019 | 客户端倒计时 | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_TimeCountDown` | 计时时长（秒）；变红时间（秒） |

### 剧情播放

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 11 | Start 时播放剧情，等待剧情播放完成后 End | ✓ | ✓ | ✓ | — | 是 | `lt_Common_TaskSystem_Action_PlayScenarioAndWaitingToEnd` | 剧情 ID |
| 29 | Start 时播放剧情，不等待直接完成 | ✓ | ✓ | ✓ | — | 是 | `lt_Common_TaskSystem_Action_PlayScenario` | 剧情 ID |
| 12 | Start 时啥也不做，等待指定 ID 剧情播放完成后 End | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_OnTargetScenarioOver` | 剧情 ID |
| 25 | 等待指定剧情指定节点开始时完成 | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_OnScenarioPlayNode` | 剧情 ID；节点 ID |
| 53 | Start 时啥也不做，等待指定 ID 剧情播放完成后黑屏 FadeOut | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_OnTargetScenarioBlackFadeOut` | 剧情 ID |
| 34 | 按顺序播放混排剧情 | ✓ | ✓ | ✓ | — | 是 | `lt_Common_TaskSystem_Action_PlayScenarioList` | 混排剧情 ID 列表（逗号分隔） |

### 战斗

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 18 | Start 时拉起指定战场区域 ID 的战斗 | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_StartBattle_ByTargetBattleArea` | BattleAreaID；BattleFieldID |
| 1005 | 拉起战斗（仅拉起，Start 失败则每 1s 重试） | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_StartBattle` | BattleAreaID；BattleFieldID |
| 1010 | 拉起战斗并监听是否胜利结束（Start 失败则每 1s 重试） | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_StarBattleAndSuccess` | BattleAreaID；BattleFieldID |
| 1014 | 拉起 B 类一镜出战斗（后续必须接 B 类剧情，剧情打点须含 StartBattle） | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_StartBScenarioBattle` | BattleAreaID；BattleFieldID |
| 1001 | 监听当前战斗胜利的瞬间（仅大世界战斗，任务拉起时须处于战斗中） | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_OnBattleFinish` | — |
| 1012 | 监听当前战斗胜利结束（收刀完成时刻，仅大世界战斗） | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_OnBattleEnd` | — |
| 1015 | 监听当前战斗失败（任何非成功均视为失败） | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_OnBattleFailed` | — |
| 1013 | 监听指定 ClusterID 发起的战斗是否成功 | ✓ | — | — | ✓ | 否 | `lt_Common_TaskSystem_Action_OnClusterDestroyed` | ClusterID；类型（1 静态 / 2 动态） |
| 1020 | 监听指定 ClusterID 巡逻怪入战 | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_OnPatrolMonsterEnterBattle` | 巡逻怪 ClusterID |
| 1022 | Start 后倒计时 X 秒强制结束当前战斗 | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_ForceFinishBattle` | 秒数；是否清理怪物及战斗衍生物（可选） |
| 31 | BOSS 血量降低到百分之多少 | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_BossHealthDownTo` | 血量百分比 |

### 关卡切换与传送

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 1002 | 跳到 P_MapData.xlsx 中的副本关卡 | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_OpenLevel` | 关卡 ID |
| 1006 | 确认玩家抵达固定 MapID 的关卡 | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_ArriveMapID` | MapID |
| 1007 | 请求切换关卡（切换关卡第一段） | ✓ | — | — | — | 否 | `lt_Common_TaskSystem_Action_QuestOpenLevel` | MapID |
| 1009 | 指定剧情 ID FadeOut/End 时切换关卡 | — | ✓ | — | — | 否 | `lt_Common_TaskSystem_Action_OnTargetScenarioFadeOutOpenLevel` | 剧情 ID；MapID |
| 1011 | （纯客户端）返回服务器玩家信息所在的地图（在实际发起跳图前完成） | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_BackToServerMap` | — |
| 1016 | 请求传送到逻辑子关卡 | ✓ | — | — | — | 否 | `lt_Common_TaskSystem_Action_TransmitToSubLevel` | MapID |
| 1021 | 切换关卡到指定 MapID，玩法结束后自动推进跳图 | ✓ | — | — | — | 否 | `lt_Common_TaskSystem_Action_OpenLevelAfterGameplay` | MapID |
| 38 | （纯客户端）进入思维空间（在实际发起关卡切换前完成） | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_TravelToMindPalace` | — |
| 40 | （纯客户端）进入思维空间并打开对应案件 ID（在实际发起关卡切换前完成） | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_TravelToMindPalaceAndOpenCase` | 案件 ID |

### 引导与 UI

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 16 | Start 时拉起指定新手引导，等待关闭后 End | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_CreateNewGuideAndWaitingToEnd` | 新手引导 ID |
| 35 | 按顺序打开常规新手引导（非战斗） | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_StartGuide` | 新手引导 ID 列表 |
| 36 | 打开战斗新手引导 | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_StartBattleGuide` | 战斗新手引导 ID |
| 41 | 开始清单式引导 | ✓ | — | ✓ | — | 否 | `lt_Common_TaskSystem_Action_StartCheckListGuide` | 引导 ID |
| 48 | 拉起图文引导（无缝） | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_StartGraphicGuide` | 图文引导 ID |
| 37 | 打开书籍解密 | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_OpenBookDecryption` | 书籍解密 ID |
| 47 | 拉起线索版 | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_CaseBoard` | 案件板 ID |
| 61 | 打开阅读收集品界面 | ✓ | — | — | — | 是 | `lt_Common_TaskSystem_Action_OpenBookUI` | BookUIID（C_CollectionBookContentTable） |

### NPC 与机关

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 32 | 监听 NPC 状态流转到 XX | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_OnNPCStateChangeTo` | NPC ID；NPC 状态 |
| 33 | 监听某一个机关的状态流转 | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_OnPuzzleStateChangeTo` | 机关 ID；机关状态（None=1/Create=2/Activate=3/FinishSuccess=4/FinishFailure=5） |
| 55 | 激活机关 | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_ActivePuzzle` | 机关 ID |
| 56 | 完成机关 | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_FinishPuzzle` | 机关 ID；是否成功完成（1 成功 / 0 中断机关） |
| 46 | 显示或隐藏特定普通对话 NPC | ✓ | ✓ | ✓ | — | 否 | `lt_Common_TaskSystem_Action_ToggleNormalNPC` | 功能 NPC ID；1 显示 / 0 隐藏 |
| 26 | 揭发任意 NPC 后完成 | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_DoExpose` | — |
| 59 | 激活伴行功能 NPC（带路或跟随）| ✓ | ✓ | — | — | 否 | `lt_Common_TaskSystem_Action_ActivateCompanion` | 功能 NPC InstanceID；1 激活 / 0 取消激活 |
| 60 | 监听伴行功能 NPC 是否到达 Spline 节点 | ✓ | — | — | — | 否 | `lt_Common_TaskSystem_Action_ArriveCompanionPoint` | 功能 NPC InstanceID；样条线节点索引（0 = 跑完整条） |

### 案件与观察玩法

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 39 | 监听案件观察玩法是否成功 | ✓ | ✓ | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_CaseInspectResult` | 观察 ID；是否成功（1 成功 / 0 失败） |
| 45 | 开启案件的观察玩法 | ✓ | ✓ | ✓ | — | 是 | `lt_Common_TaskSystem_Action_StartCaseInspect` | 观察 ID |

### 拍照与相机

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 52 | 任务相机检测目标拍照完成 | ✓ | ✓ | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_TakePhoto` | 检测组 ID（关联 C_PhotoDetectionGroupTable） |
| 58 | 任务动画相机 | ✓ | ✓ | — | — | 否 | `lt_Common_TaskSystem_Action_CameraAction` | 任务相机实例表 ID（C_TaskCameraActionInstance） |
| 62 | 播放 LevelSequence | ✓ | — | — | — | 否 | `lt_Common_TaskSystem_Action_PlaySequence` | 实例 ID（任务 ID + 类型枚举 + 序号 Index）；播放第几个 Sequence（从 1 开始） |

### 存档与区域

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 28 | 目标存档点存档完成时完成此 Action | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_OnTargetSavePointFinished` | 存档点 ID |
| 44 | 监听房产开业完成状态 | ✓ | ✓ | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_HouseSubStateChanged` | HouseID；房产状态 |
| 49 | 监听是否进入 POI 区域 | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_EnterPOIRegion` | POI 任务 ID |
| 50 | 监听是否离开 POI 区域 | ✓ | — | ✓ | ✓ | 否 | `lt_Common_TaskSystem_Action_LeavePOIRegion` | POI 任务 ID |

### 编队

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 51 | 设置当前大世界编队 1 号位为主角（非任务编队） | ✓ | ✓ | ✓ | — | 是 | `lt_Common_TaskSystem_Action_ChangeCharacterInTeam` | — |
| 54 | 叙事副本临时编队切换（参数为 0 时不等黑屏直接推进） | ✓ | ✓ | ✓ | — | 是 | `lt_Common_TaskSystem_Action_ChangeTmpTeam` | 参数（0 = 不等黑屏） |

### 复合 Action 组（ActionID 100+）

| ID | 功能描述 | Action | Post | Fail | 存档 | 排队 | ActionKey | 参数 |
|----|---------|:------:|:----:|:----:|:----:|:----:|-----------|------|
| 101 | B 类剧情 + B 类剧情一镜出战斗 | ✓ | — | — | — | 是 | `lt_Common_TS_ActionGroup_PlayBScenarioAndStartBattleBoss` | 剧情混排列表；battleAreaID；battleFieldID |
| 102 | 剧情 + 普通战斗（战斗类型 1010 / 1013） | ✓ | — | — | — | 是 | `lt_Common_TS_ActionGroup_PlayScenarioAndStartBattle` | 剧情混排列表；战斗类型；battleAreaID + battleFieldID |
| 103 | 交互 + 演出（NPC 状态流转后播放剧情） | ✓ | — | — | ✓ | 否 | `lt_Common_TS_ActionGroup_NPCAndScenario` | NPCID#目标状态；剧情列表；是否等待剧情结束 |
| 104 | 剧情 + 观察玩法的混排 | ✓ | — | — | — | 是 | `lt_Common_TS_ActionGroup_MixScenarioAndInspect` | 玩法列表；参数列表 |

### 废弃 Action（不应在新配置中使用）

| ID | 功能描述 | ActionKey |
|----|---------|-----------|
| 42 | 动态加载子关卡 | `lt_Common_TaskSystem_Action_LoadSubLevels` |
| 43 | 动态卸载子关卡 | `lt_Common_TaskSystem_Action_UnloadSubLevels` |
| 1003 | 锁定玩家切换角色 | `lt_Common_TaskSystem_Action_LockCharacterChange` |
| 1004 | 解锁玩家切换角色 | `lt_Common_TaskSystem_Action_UnLockCharacterChange` |

---

## 服务端 Action 表

服务端 Action 由 `server_target_type` 字段标识，挂在对应 Action 的服务器侧逻辑上。口语中常说的**"服务端行为 X"**即指 server_target_type = X 的服务端 Action。

**数据逻辑类型说明**

| 类型 | 含义 |
|------|------|
| `-` / 空 | 纯客户端上报，服务器仅记录/存档，不做额外逻辑 |
| `Modify` | 写入操作（下发道具、解锁数据等），会修改玩家数据 |
| `Check` | 检测条件，满足时 Action 完成，不修改数据 |
| `Stat` | 统计类，从接取 Action 开始累计 |
| `Special` | 特殊逻辑（战斗结束、倒计时等） |
| `EnterMap` | 跳图校验，有特殊跳图处理流程 |
| `Realtime` | 实时数值检测 |

### 无操作

| server_target_type | 作用 | 说明 |
|-------------------|------|------|
| 0（或留空） | 无操作 | 该 Action 为纯客户端事件，客户端上报才完成。服务器仅记录上传数据，如需存档则存档 |

### 道具与资源

| server_target_type | 作用 | 类型 | 参数1 | 参数2 | 参数3 |
|-------------------|------|------|-------|-------|-------|
| 1 | 下发道具 | Modify | 道具表（`id1#num1\|id2#num2\|...`） | 是否检查背包（0 不检查 / 1 检查，已有则不下发） | — |
| 2 | 扣除道具（背包不足则推进失败） | Modify | 道具表（同上） | — | — |
| 3 | 获得道具统计（从接取开始累计，不支持同 Action 混配多种道具） | Stat | 道具 ID | 道具数量 | — |

### 地图与跳图

| server_target_type | 作用 | 类型 | 参数1 | 参数2 | 参数3 |
|-------------------|------|------|-------|-------|-------|
| 4 | 当前地图校验（完整地图 ID）。EnterMap 完成后，若最终跳图 ID 等于配置地图 ID 则完成，否则走回滚流程。SC_Fin_Enter_Map 下发前不推送 Ntf，任务数据随 SC_Fin_Enter_Map 携带 | EnterMap | 地图 ID（P_MapDataTable:ID） | — | — |
| 13 | 退出地图（退出副本填副本对应地图 ID） | Check | 地图 ID | — | — |
| 23 | 当前 WorldId 校验（功能同 type 4，但参数为 WorldId；版署分支可暂用 type 4 平替） | EnterMap | WorldId（P_MapDataTable:WorldID） | 是否只检查进入地图（默认检查） | — |
| 44 | 设置跳图坐标（set 玩家下一次跳图的坐标和朝向） | Modify | 地图 id（必填） | 坐标（x,y,z） | 朝向（x,y,z） |
| 46 | 开始进入地图（触发点在客户端发送 EnterMap 协议时，非 EnterMapFini） | EnterMap | 地图 ID（P_MapDataTable:ID） | — | — |

### 任务投放

| server_target_type | 作用 | 类型 | 参数1 | 参数2 |
|-------------------|------|------|-------|-------|
| 15 | 投放任务（正在进行中 / 已完成且不可重复接取的不会重复投放） | Modify | 任务 ID | — |
| 20 | 监听任务完成（从接取该 Action 开始；若目标任务永远不可接取则该 Action 永远不会完成） | Check | 任务 ID | 任务类型 |

### 冒险等级与解锁

| server_target_type | 作用 | 类型 | 参数1 | 参数2 |
|-------------------|------|------|-------|-------|
| 6 | 冒险等级判定（当前冒险等级 >= 配置值时完成） | Realtime | 冒险等级 | — |
| 29 | 条件解锁（解锁条件 ID 满足时完成） | Check | 解锁条件 ID（P_UnlockConditionTable） | — |
| 30 | 引导解锁（解锁配置的引导 ID） | Modify | 引导 ID（多个用逗号分隔） | — |
| 32 | 解锁角色（解锁某角色时完成） | Check | 角色 ID（P_CharacterTable） | 先前已解锁是否自动完成（0 否 / 1 是） |

### 战斗

| server_target_type | 作用 | 类型 | 参数1 | 参数2 | 参数3 |
|-------------------|------|------|-------|-------|-------|
| 11 | 结束战斗/战斗结束（一次战斗上报时按结果推进）| Special | 结果枚举（1 成功 / 2 团灭失败 / 3 特殊失败） | 战场 ID（不填表示任意战斗） | — |
| 12 | 倒计时（接取后开启计时，结束自动完成；玩家下线停止计时） | Special | 倒计时时间（秒） | — | — |
| 28 | 副本完成 | Check | 副本 ID（P_RepeatedDungeonsTable） | 次数（默认 1） | — |

### 案件系统

| server_target_type | 作用 | 类型 | 参数1 | 参数2 |
|-------------------|------|------|-------|-------|
| 7 | 解锁案件 | Modify | 案件 ID | — |
| 8 | 发放线索（多个用 # 分隔） | Modify | 线索 ID | — |
| 9 | 发放证物 | Modify | 证物 ID | — |
| 10 | 证物破解判定 | Check | 证物 ID | — |
| 16 | 放置线索（接取时线索已贴则直接完成） | Check | 线索 ID（P_CaseClueTable） | — |
| 17 | 获得线索（接取时已获得则直接完成） | Check | 线索 ID（多个用 # 分隔） | 检测模式（不填/1 任意满足 / 2 全部满足） |
| 18 | 推进案件板阶段（阶段 X 完成时完成） | Check | 阶段 ID（P_CaseStageTable） | — |
| 19 | 破解一个证物（未持有则直接发放已破解版本） | Modify | 证物 ID | — |
| 34 | 案件推进到固定阶段 | Modify | 案件 ID | 阶段 ID |
| 35 | 隐藏案件（从此客户端不再显示） | Modify | 案件 ID | — |
| 36 | 检测案件是否公布 | Check | 案件 ID | 阶段 ID |

### 采集与地图标记

| server_target_type | 作用 | 类型 | 参数1 | 参数2 | 参数3 |
|-------------------|------|------|-------|-------|-------|
| 5 | 生成采集物（按 P_TaskPersistent.xlsx 规则生成） | Modify | TaskPersistent 表格 ID | — | — |
| 22 | 解锁 POI | — | — | — | — |
| 27 | 和采集物交互（交互时收集到指定物品即完成，配 0 表示通配） | Check | 物品 ID（0 通配） | 采集物 ID（0 通配） | — |
| 31 | Set 玩家某地图的 savepoint（不填 mapid 或填 0，跳图时生效） | Modify | mapid | savepointid | — |
| 45 | 采集战斗生成的采集物 | Check | 战斗 battlefieldid（必填） | — | — |

### 房产

| server_target_type | 作用 | 类型 | 参数1 |
|-------------------|------|------|-------|
| 14 | 购买房产 | Check | 房产 ID |
| 24 | 房地产开业（状态从未开业转为开业时完成） | Check | 房产 ID |

### 其他玩法

| server_target_type | 作用 | 类型 | 参数1 | 参数2 |
|-------------------|------|------|-------|-------|
| 21 | [通缉令] 与某 NPC 交互后完成 | Check | NPC 类型（P_WantedPosterNPC:npctype） | — |
| 25 | 成功揭发 X 次后完成 | Check | 次数 | — |
| 26 | 等待大世界时间到具体时间点 | Check | 大世界时间（分钟） | — |
| 33 | 通缉令通关（老版肉鸽），检测通关次数 | Check | 通缉令 ID（0 表示任意） | 次数（0 也表示 1 次） |
| 37 | 赛道完成 | Check | 赛道 ID | — |
| 38 | 成就达成 | Check | 成就 ID | — |
| 39 | 通缉令完成 | Check | 通缉令 ID | — |
| 40 | 发信完成 | Check | 信件 ID | — |
| 41 | 回信完成 | Check | 信件 ID | 回复选项 ID |
| 42 | 好感度送礼完成（角色 ID 配 0 表示通配） | Check | 角色 ID | — |
| 43 | 通关深渊（深渊 ID 配 0 表示通配） | Check | 深渊 ID | — |
| 57 | 准备赛马数据 | — | trackID | CharacterID |

---

## 注意事项

### 与战斗相关的服务端 Action 完整列表

| server_target_type | 作用 | 类型 | 关键参数 |
|-------------------|------|------|---------|
| 11 | 结束战斗/战斗结束（按结果推进） | Special | 结果枚举（1 成功 / 2 团灭失败 / 3 特殊失败）；战场 ID（不填=任意） |
| 33 | 通缉令通关（老版肉鸽），检测通关次数 | Check | 通缉令 ID（0 表示任意）；次数（0 也表示 1 次） |
| 39 | 通缉令完成 | Check | 通缉令 ID |
| 43 | 通关深渊（深渊 ID 配 0 表示通配） | Check | 深渊 ID |
| 45 | 采集战斗生成的采集物 | Check | 战斗 battlefieldid（必填） |

> **说明：** type 11 是最常用的服务端战斗结束监听，和客户端 1010/1001/1012 配合使用；type 12 对应客户端 1022（倒计时强制结束战斗）；副本/深渊/通缉令类型均通过战斗结果来触发完成。

---

### 与战斗相关的客户端 Action 完整列表

| ID | 功能 |
|----|------|
| 18 | 拉起指定战场区域的战斗（Start 失败不重试） |
| 1005 | 拉起战斗，仅拉起，Start 失败每 1s 重试 |
| 1010 | 拉起战斗并监听是否胜利结束，Start 失败每 1s 重试 |
| 1014 | 拉起 B 类一镜出战斗（后续必须接 B 类剧情，剧情打点须含 StartBattle） |
| 1001 | 监听当前战斗胜利的瞬间（仅大世界战斗，任务拉起时须处于战斗中） |
| 1012 | 监听当前战斗胜利结束（收刀完成时刻，仅大世界战斗） |
| 1015 | 监听当前战斗失败（任何非成功均视为失败） |
| 1013 | 监听指定 ClusterID 发起的战斗是否成功 |
| 1020 | 监听指定 ClusterID 巡逻怪入战 |
| 1022 | Start 后倒计时 X 秒强制结束当前战斗 |
| 31 | BOSS 血量降低到指定百分比 |
| 101 | 复合：B 类剧情 + B 类一镜出战斗 |
| 102 | 复合：剧情 + 普通战斗（战斗类型 1010 / 1013） |
