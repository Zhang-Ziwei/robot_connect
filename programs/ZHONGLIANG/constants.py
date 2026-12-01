"""中粮导航点位。坐标在 robot_config.json，现场可增删。"""

from __future__ import annotations

import os

from infrastructure.pose_loader import get_active_project, load_nav_poses


class NavigationPose:
    """由配置提供实际导航坐标；没有配置时不提供虚构的默认点位。"""


_ZHONGLIANG_POSE_DEFAULTS = {}
_poses = load_nav_poses(
    project="ZHONGLIANG",
    defaults=_ZHONGLIANG_POSE_DEFAULTS,
    project_config_dir=os.path.dirname(__file__),
    allow_extra_keys=True,
)
for _name, _pose in _poses.items():
    setattr(NavigationPose, _name, _pose)


MATERIAL_EVENT = "ZL_MATERIAL"
SCAN_EVENT = "ZL_SCAN_RESULT"
CAN_PLACE_EVENT = "ZL_CAN_PLACE"

# 机器人程序里的 task 名，需与现场动作表核对。
TASK_GRAB_TO_REAR = "grab_to_rear"
TASK_PICK_REAR = "pick_rear"
TASK_PLACE_MESH = "place_mesh"
TASK_PICK_MESH_PLACE = "pick_mesh_place"
TASK_PICK_SCAN_PLACE = "pick_scan_place"
TASK_PLACE_SLOT = "place_slot"
