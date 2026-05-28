# 【小剧场】NPC移动配置教程

> 来源: https://rzvo5fieru.feishu.cn/wiki/Vb5xwZIAHiLQHvke6qhc34HGntM

## 适用范围

适用于需要在小剧场场景中配置可移动 NPC 交互物的策划或技术策划。

> 提醒：本教程各步骤引用的蓝图、表格较多，建议为测试类资产统一命名后缀，并将常用路径收藏，方便查找。

---

## 一、交互物创建

### 1. 蓝图创建

**1.1 创建交互物状态类**

复制以下蓝图并重命名：

```
/Game/LogicRes/DevelopGame/InteractableObject/NPC/Theater/BP_InteractableActorMovableNPC_Theater
```

**1.2 创建交互物形象（Actor）**

1. 找到基类蓝图：
   ```
   /Game/InteractableObjectActor/NPC/BP_InteractableActorMovableNPCBase
   ```
2. 创建子类蓝图，重命名后移动至：
   ```
   /Game/InteractableObjectActor/NPC/Theater/<角色名>/
   ```

> 注：该路径下文件夹较多且存在重名文件夹，建议多开内容浏览器或将常用路径加入收藏夹。

### 2. 交互物表格配置

表格路径：

```
Project\Designer\Excel\InteractingObject\C_InteractingObjectType.xlsx
```

**Sheet1（状态类配置）：**

| 字段 | 说明 |
|------|------|
| `ID` | 唯一 ID，必须与对应策划确认后使用 |
| `TargetActorPath` | 填写 1.1 中创建的交互物状态类路径 |

**Sheet2（Actor 形象配置）：**

| 字段 | 说明 |
|------|------|
| `ID` | 唯一 ID，默认与状态 ID 一致 |
| `TargetActorPath` | 填写 1.2 中创建的交互物 Actor 路径 |

**Sheet3（交互物主配置）：**

| 字段 | 说明 |
|------|------|
| `ID` | 唯一 ID，该交互物 ID |
| `StateLoaderTypeID` | 交互物使用的状态 ID（来自 `C_InteractingObjectTypeTable`） |
| `InteractingActorTypeID` | 交互物使用的 Actor ID（来自 `C_InteractingActorTypeTable`） |
| `HeavyType` | 交互物重量类型 |
| `Description` | 交互物描述，在关卡编辑器中显示 |

配置完成后，保存并导表。

### 3. 交互物 Actor 形象配置

**3.1 获取 NPC 模型信息**

通过演员表 `DT_PlotAvatar_SceneNPC` 找到目标 NPC 的 `AvatarMeshAsset` 配置，双击打开，确认：
- **红框**：主 Mesh（携带骨骼）
- **黄框**：第二级 Mesh

**3.2 将模型配置进 Actor 蓝图（1.2 创建的蓝图）**

1. 将主 Mesh 配置到 `SPSkeletalMesh` 中
2. 将二级 Mesh 配置到 `SPSkeletalMesh` 下的次级 Mesh 槽中；数量不够时，手动添加 `SkeletalMesh` 子组件并移动至 `SPSkeletalMesh` 下，建议重命名方便识别
3. 调整人物朝向，使其与样条线方向一致

**3.3 创建动画蓝图和行走混合空间**

1. 以以下蓝图为基类创建子蓝图：
   ```
   /Game/InteractableObjectActor/NPC/MovableNPC_ABPBase
   ```
2. 根据主 Mesh 获取骨骼信息（通常在主 Mesh 同目录下），将子蓝图绑定到该骨骼
3. 在动画蓝图同目录下，右键 → 动画 → 混合空间，选择与动画蓝图相同的骨骼，创建混合空间
4. 打开混合空间，修改轴参数，将所需动画拖入坐标系（如 `AN_Munin_N_M_WalkLoop_F`、`AN_Plot_Munin_N_Stand_Idle_Loop`、`AN_Munin_N_M_RunLoop_F`）
5. 打开混合采样器，修改各锚点参数
6. 打开动画蓝图，将默认混合空间替换为刚创建的混合空间
7. 打开 Actor 蓝图，点击 `SPSkeletalMesh`，将动画类改为刚创建的动画蓝图
8. 在构建函数中拉入 `Set Leader Pose Component` 节点：
   - `SPSkeletalMesh` 连接 `New Leader Bone Component`
   - 其他次级 Mesh 连接 `Target`

> 记得随时编译并保存！

### 4. 蒙太奇制作（按需）

若该交互物需要播放动画，执行以下步骤：

1. 创建蒙太奇资产并重命名
2. 将动画资产拖入 `DefaultGroup` 轨道
3. 右键轨道任意区域 → 新建蒙太奇片段，根据用途命名 Tag（如循环动画命名为 `loop`），调整 Tag 位置对齐动画头尾
4. 配置蒙太奇播放逻辑（如：从 `default` 播放到 `loop`，`loop` 后继续播放 `loop` 实现循环）

> 参考视频：[UE蒙太奇混合教程（B站）](https://www.bilibili.com/video/BV18J4m1p7y1/)，不明白可询问 @孙嘉辉。

---

## 二、行走配置

### 1. 创建工作区

1. 打开关卡（如 `/Game/Maps/WP/SP_OW_Main/SP_OW_Main`）
2. 切换到关卡编辑模式：选择 `SPLevelEditorMode`
3. 若首次使用，创建以自己名字命名的工作区
4. 配置工作区的坐标与范围，依次点击确认

### 2. 布点并添加交互物

1. 点击 **Create New**，输入唯一 ID
2. 配置该点的 Box 范围（玩家进入此范围可与该机关交互）
3. 在布点下双击创建交互物，选择目标交互物后点击 **Create**，输入 ID（该 ID 仅需在当前布点下不重复）

### 3. 编辑样条线

选中样条线后进行编辑：

- `Alt + 坐标拖拽`：新增样条点
- 右键样条线：在中间插入样条点
- 移动、新增样条点，使样条线贴合地形，并在需要停顿播放动画的位置打上样条点

编辑完成后，在编辑器内操作将修改后的样条线引用到 Actor 蓝图中。

### 4. 交互物状态切换配置

**4.1 状态切换原理**

打开 1.1 中创建的交互物状态类蓝图，核心配置在 `State Flow Config` 下：

- 交互物创建时默认处于状态 `0`
- 每一组数据定义一条状态切换规则
- 示例：
  - 当前状态 = `0`，玩家靠近 200 范围内 → 进入状态 `2`
  - 当前状态 = `1`，收到 `key = LogicEvent_NpcPassed6` 消息 → 进入状态 `3`
- 状态只能按配置的路径切换，不能跨状态跳转

**4.2 Actor 在各状态下的行为**

打开 1.2 中创建的交互物 Actor 蓝图，按状态配置行为（可多组）：

- 示例：
  - 状态 `1`：以速度 `180` 移动至样条点 `4`
  - 状态 `2`：速度 `0`，在样条点 `4` 播放蒙太奇动画
- 注意：`TargetIndex` 必须配置正确，即使仅播放动画也需要指定目标样条点

**4.3 机关规则配置**

1. 依次操作打开 `Puzzle Rule Editor`，执行一次保存（无论是否有条件和行为，都必须先保存一次）
2. 创建条件：选择类型并填写 ID（不重复即可）
   - `State`：交互物状态 = 配置值时触发
   - `Message`：交互物移动到指定样条点时触发，格式固定为 `LogicEvent_NpcPassed{样条点编号}`（如 `LogicEvent_NpcPassed4` 代表样条点 4）
3. 创建行为：选择类型并填写 ID
   - `LogicKey`：发送通知，与条件 `Message` 结合使用，Key 格式与 Message 相同
   - `CustomEvent`：触发自定义事件（如播放镜头、拉起剧情），`EventName` 可自行定义
4. 在行为中配置对应的事件类型及参数，`EventName` 必须与行为中的 `EventName` 一致
5. 点击 **Save All**，重新打开 `Puzzle Rule Editor`，点击刷新
6. 在右侧新增规则：满足什么条件 → 执行什么行为
7. 配置完毕后，点击保存，再次点击 **Save All**

**4.4 测试**

1. 点击 **Save Debug Info**，等待 CMD 命令行执行完毕
2. 在关卡内右键 → **在此处运行** 进行测试

---

## 三、上传

提交以下内容到 Perforce：

**1. 新增蓝图**

```
\Project\Content\InteractableObjectActor\NPC\
```

**2. Puzzle 工作区 JSON**

```
\Project\Content\SceneManagement\Static\100\PuzzleEditMode\
```

**3. 机关 DT 数据表和 JSON 配置**

```
\Project\Content\LogicRes\
```

**4. 表格配置与导表数据**

提交 `C_InteractingObjectType.xlsx` 的导表输出文件。
