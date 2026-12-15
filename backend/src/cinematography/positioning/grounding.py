"""Read Unity navigation samples and select grounded character root positions."""

import json
import math
from pathlib import Path


GROUND_HEIGHT_TOLERANCE = 0.12  # Same vertical correction budget as the Unity ground validator.
GROUND_HORIZONTAL_TOLERANCE = 0.05


def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def load_scene_grid(scene_id, resource_dir, config=None):
    """Read a configured ScenePackage or a local export without changing its files."""
    config = config or {}
    relative = config.get('scenes', {}).get(scene_id)
    if relative and config.get('home'):
        home = Path(config['home']).resolve()
        directory = (home / relative).resolve()
        directory.relative_to(home)
        candidates = list(directory.glob('*_scene_grid.json'))
    else:
        exports = (Path(resource_dir) / 'scene_exports').resolve()
        directory = (exports / scene_id).resolve()
        directory.relative_to(exports)
        candidates = list(directory.glob('*_scene_grid.json'))
        flat = exports / f'{scene_id}_scene_grid.json'
        if flat.is_file():
            candidates.append(flat)
    if len(candidates) != 1:
        raise ValueError(f'场景 {scene_id} 缺少唯一的 ScenePackage 网格文件。'
                         '请配置场景包路径或将同版导出放入 resources/scene_exports/<scene_id>/；'
                         '人物落地需要已验证的 NavMesh nav_position，不能使用锚点高度。')
    path = candidates[0]
    grid = _read(path)
    if grid.get('scene_id') != scene_id or grid.get('coordinate_system') != 'Unity_XZ':
        raise ValueError(f'场景 {scene_id} 的导航网格场景或坐标系不一致。')
    if grid.get('navigation_file'):
        filename = Path(grid['navigation_file'].replace('\\', '/')).name
        navigation = _read(path.parent / filename)
        if (navigation.get('scene_id') != scene_id
                or navigation.get('export_id') != grid.get('export_id')):
            raise ValueError(f'场景 {scene_id} 的网格与导航文件不属于同次导出。')
    return grid


class NavMeshGrounding:
    """Use exact exported navigation XYZ, retaining the selected cell and region."""

    def __init__(self, grid):
        if not grid or grid.get('coordinate_system') != 'Unity_XZ':
            raise ValueError('人物点位需要 Unity_XZ ScenePackage 的 NavMesh 地面采样，不能使用锚点高度。')
        self.regions = {row['id']: row['name'] for row in grid['regions']}
        if len(self.regions) != len(grid['regions']):
            raise ValueError('场景包含重复的区域编号。')
        self.cells = {}
        seen = set()
        bounds = grid.get('scene_bounds') or {}
        for row in grid['cells']:
            cid, region = row.get('cell_id'), row.get('region_id')
            if not cid or cid in seen:
                raise ValueError(f'场景网格编号缺失或重复：{cid}')
            seen.add(cid)
            if (region not in self.regions or row.get('static_occupied')
                    or not all(row.get(key) is True for key in
                               ('navigation_verified', 'valid_stand', 'available', 'walkable'))):
                continue
            nav = row.get('nav_position')
            if not isinstance(nav, dict):
                continue
            point = [nav.get(axis) for axis in 'xyz']
            if any(type(value) not in (int, float) or not math.isfinite(value) for value in point):
                continue
            if bounds and any(abs(nav[axis] - bounds['center'][axis]) > bounds['size'][axis] / 2 for axis in 'xz'):
                continue
            self.cells[cid] = {'x': point[0], 'y': point[1], 'z': point[2],
                               'cell_id': cid, 'region_id': region, 'layer_id': row.get('layer_id', '')}

    def select(self, region_name, desired, occupied):
        if any(type(desired.get(axis)) not in (int, float) or not math.isfinite(desired[axis]) for axis in 'xz'):
            raise ValueError(f'区域 {region_name} 的选点偏好缺少有限的 XZ 坐标。')
        candidates = [row for row in self.cells.values()
                      if self.regions[row['region_id']] == region_name
                      and tuple(row[axis] for axis in 'xyz') not in occupied]
        if not candidates:
            raise ValueError(f'区域 {region_name} 没有足够的已验证可站立 NavMesh 地面点，无法生成角色点位。')

        def distance(row):
            return (row['x'] - desired['x']) ** 2 + (row['z'] - desired['z']) ** 2

        candidates.sort(key=lambda row: (distance(row), row['cell_id']))
        chosen = candidates[0]
        # An anchor's transform height cannot identify the floor of stacked NavMeshes.
        if any(abs(distance(row) - distance(chosen)) <= 1e-6
               and abs(row['y'] - chosen['y']) > GROUND_HEIGHT_TOLERANCE
               and not (chosen['layer_id'] and chosen['layer_id'] == row['layer_id'])
               for row in candidates[1:]):
            raise ValueError(f'区域 {region_name} 的目标位置对应多个楼层的 NavMesh，请明确楼层或拆分区域。')
        occupied.add(tuple(chosen[axis] for axis in 'xyz'))
        return dict(chosen)

    def validate_placements(self, spatial):
        """Reject floating native results while preserving approved bytes and hashes."""
        for placement in spatial['placements']:
            cell = self.cells.get(placement.get('cell_id'))
            pid = placement['placement_id']
            if cell is None or cell['region_id'] != placement.get('region_id'):
                raise ValueError(f'点位 {pid} 未引用有效的 NavMesh 地面网格，请使用同版场景包重新规划。')
            position = placement.get('position')
            if (not isinstance(position, list) or len(position) != 3
                    or any(type(value) not in (int, float) or not math.isfinite(value) for value in position)):
                raise ValueError(f'点位 {pid} 缺少有限的 XYZ 坐标。')
            y = position[1]
            if abs(y - cell['y']) > GROUND_HEIGHT_TOLERANCE + 1e-6:
                raise ValueError(f'点位 {pid} 的高度 {y:g} 与 NavMesh 地面 {cell["y"]:g} 不一致；'
                                 '已阻止发布，请重新规划，不能直接改写已批准空间解。')
            if math.hypot(position[0] - cell['x'], position[2] - cell['z']) > GROUND_HORIZONTAL_TOLERANCE + 1e-6:
                raise ValueError(f'点位 {pid} 的 XZ 与引用的 NavMesh 采样不一致，请重新规划地面点位。')
