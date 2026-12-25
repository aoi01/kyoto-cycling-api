"""
app/services/route_calculator.py

ルート計算サービス

A*アルゴリズムとサブグラフ化による最適化されたルート探索を提供。
道路の種類と自転車用の空間（is_safe属性）を考慮した重み付けルーティング。
右左折、信号、信号の無い交差点のコストも考慮。

公式ドキュメント:
- NetworkX A*: https://networkx.org/documentation/stable/reference/algorithms/generated/networkx.algorithms.shortest_paths.astar.astar_path.html
- NetworkX subgraph_view: https://networkx.org/documentation/stable/reference/classes/generated/networkx.classes.graphviews.subgraph_view.html
"""
import math
import heapq
from typing import Optional, Callable, Union, Tuple
from dataclasses import dataclass
import networkx as nx
import numpy as np

from app.models.parking import Parking
from app.models.port import Port
from app.services.turn_calculator import (
    calculate_bearing,
    calculate_turn_angle,
    classify_turn_with_direction,
    get_turn_cost,
)


# =============================================================================
# データクラス
# =============================================================================

@dataclass
class RouteResult:
    """
    ルート計算結果

    Attributes:
        nodes: ルートを構成するノードIDリスト
        coordinates: 座標リスト [[経度, 緯度], ...]
        distance: 総距離（メートル）
        duration: 所要時間（秒）
        safety_score: 走りやすさのスコア（0-10）。道の種類から決めた目安で、事故の少なさではない
        safe_distance: 自転車用の空間がある道（is_safe）の距離（メートル）
        normal_distance: それ以外の道の距離（メートル）
        turn_count: ターン回数（直進以外の曲がり回数）
        right_turn_count: 右折回数
        left_turn_count: 左折回数
    """
    nodes: list[int]
    coordinates: list[list[float]]
    distance: float
    duration: float
    safety_score: float
    safe_distance: float
    normal_distance: float
    turn_count: int = 0
    right_turn_count: int = 0
    left_turn_count: int = 0


# =============================================================================
# 重み計算
# =============================================================================

class WeightCalculator:
    """
    エッジ重み計算クラス

    道路の種類と、自転車用の空間の有無（is_safe）から「走りにくさ」を決め、
    安全度（1-5）でその効き具合を変える。

        係数 = 1 + (走りにくさ - 1) × 安全度の効き具合
        重み = 長さ × 係数

    is_safe は、JARTIC の交通規制データで自転車用の空間があるとされた道。
    約9割が幹線・準幹線道路なので、is_safe だけで優遇すると、安全度を上げるほど
    幹線道路に誘導してしまう。そのため is_safe は「同じ種類の道路の中で走りやすい」
    という意味で使い、幹線道路が住宅街の道より優先されることはない。

    走りにくさの値は、次の研究が示す大小関係に合わせた仮の値で、
    京都の事故データで調整したものではない。
    - 住宅街の道は幹線道路より負傷のリスクが低い:
      https://pmc.ncbi.nlm.nih.gov/articles/PMC6004034
      https://pmc.ncbi.nlm.nih.gov/articles/PMC3519333
    - 交通量の多い道は避けられ、自転車道は好まれる:
      https://ppms.trec.pdx.edu/media/1307553839HIVYEAW.pdf
    """

    # 道路の種類（OSM の highway）ごとの走りにくさ: (is_safe=True, is_safe=False)
    # 参照: https://wiki.openstreetmap.org/wiki/Key:highway
    ROAD_DIFFICULTY = {
        'cycleway': (0.85, 0.85),
        'residential': (1.0, 1.0),
        'living_street': (1.0, 1.0),
        'unclassified': (1.0, 1.0),
        'pedestrian': (1.0, 1.0),
        'service': (1.3, 1.3),
        'path': (1.4, 1.4),
        'track': (1.4, 1.4),
        'tertiary': (1.1, 1.4),
        'secondary': (1.3, 1.8),
        'primary': (1.4, 2.2),
        'trunk': (1.4, 2.2),
    }
    # 上の表に無い種類（busway など）と、種類の情報が無い道
    DEFAULT_DIFFICULTY = (1.0, 1.6)
    # access=no / private の道（OSM では通行に許可が必要）
    RESTRICTED_DIFFICULTY = 5.0

    # 安全度ごとの、走りにくさの効き具合（1.0 で表の値そのまま）
    SAFETY_STRENGTH = {1: 0.25, 2: 0.6, 3: 1.0, 4: 1.25, 5: 1.5}

    @staticmethod
    def clamp_safety(safety: int) -> int:
        """範囲外の値を1-5にクリップ"""
        return max(1, min(5, safety))

    @staticmethod
    def get_strength(safety: int) -> float:
        """安全度に応じた、走りにくさの効き具合"""
        return WeightCalculator.SAFETY_STRENGTH[WeightCalculator.clamp_safety(safety)]

    @staticmethod
    def get_difficulty(
        highway: Union[str, list, None], is_safe: bool, access: Union[str, list, None] = None
    ) -> float:
        """
        道路の走りにくさ（1.0 が住宅街の道、大きいほど走りにくい）

        OSMnx は複数の道をまとめたエッジでタグをリストにするため、
        リストの場合は最も走りにくい種類を採用する。
        """
        if any(value in ('no', 'private') for value in _as_list(access)):
            return WeightCalculator.RESTRICTED_DIFFICULTY

        column = 0 if is_safe else 1
        table = WeightCalculator.ROAD_DIFFICULTY
        default = WeightCalculator.DEFAULT_DIFFICULTY
        return max(
            (table.get(_base_highway(h), default)[column] for h in _as_list(highway)),
            default=default[column],
        )

    @staticmethod
    def get_factor(difficulty: float, safety: int) -> float:
        """走りにくさと安全度から、長さに掛ける係数を計算"""
        return 1.0 + (difficulty - 1.0) * WeightCalculator.get_strength(safety)

    @staticmethod
    def get_min_factor(safety: int) -> float:
        """最も走りやすい道の係数。A*の見積もりが実際のコストを超えないように使う"""
        easiest = min(
            min(pair)
            for pair in (*WeightCalculator.ROAD_DIFFICULTY.values(),
                         WeightCalculator.DEFAULT_DIFFICULTY)
        )
        return min(1.0, WeightCalculator.get_factor(easiest, safety))

    @staticmethod
    def calculate_weight(
        length: float,
        is_safe: bool,
        safety: int,
        highway: Union[str, list, None] = None,
        access: Union[str, list, None] = None,
    ) -> float:
        """エッジの重み（コスト）を計算"""
        difficulty = WeightCalculator.get_difficulty(highway, is_safe, access)
        return length * WeightCalculator.get_factor(difficulty, safety)

    @staticmethod
    def get_comfort_score(difficulty: float) -> float:
        """走りにくさを 0-10 の走りやすさに変換（自転車道が10、自転車用の空間が無い幹線道路が0）"""
        table = WeightCalculator.ROAD_DIFFICULTY
        easiest, hardest = table['cycleway'][1], table['trunk'][1]
        return max(0.0, min(10.0, (hardest - difficulty) / (hardest - easiest) * 10))


def _as_list(value: Union[str, list, None]) -> list:
    """OSM のタグの値をリストにそろえる"""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _base_highway(highway: str) -> str:
    """primary_link などの接続路を、つながる道路と同じ種類として扱う"""
    return highway.removesuffix('_link')


# =============================================================================
# 交差点のコスト（メートル相当）
# =============================================================================

# 信号の待ち時間
SIGNAL_COST = 15
# 信号のある交差点での右折。二段階右折で信号をもう一度待つ
TWO_STAGE_RIGHT_TURN_COST = 15
# 以下は安全度に応じて増減する
SMALL_INTERSECTION_COST = 15       # 細い道どうしの、信号の無い交差点（出会い頭）
UNSIGNALED_CROSSING_COST = {       # 細い道から、信号の無い大きな道を横断する
    3: 140,                        # tertiary
    4: 200,                        # secondary 以上
}
UNSIGNALED_RIGHT_TURN_COST = 100   # 信号の無い幹線道路の交差点での右折

# 道路の大きさ。表に無い種類は細い道（1）とみなす
MINOR_ROAD, MEDIUM_ROAD, MAJOR_ROAD = 1, 3, 4
ROAD_CLASS = {
    'trunk': MAJOR_ROAD, 'primary': MAJOR_ROAD, 'secondary': MAJOR_ROAD,
    'tertiary': MEDIUM_ROAD,
}


# =============================================================================
# 地理計算ユーティリティ
# =============================================================================

def haversine_distance(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """
    2点間のHaversine距離（メートル）
    
    参照: https://pypi.org/project/haversine/
    """
    R = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    
    a = (math.sin(delta_phi / 2) ** 2 +
         math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2)
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


def create_heuristic(G: nx.MultiDiGraph, target_node: int, scale: float = 1.0) -> Callable:
    """
    A*用ヒューリスティック関数を生成

    見積もりが実際のコストを超えると最短経路が保証されないため、
    1mあたりの最小コストを scale に渡す。
    
    参照: https://networkx.org/documentation/stable/reference/algorithms/generated/networkx.algorithms.shortest_paths.astar.astar_path.html
    """
    target_x = G.nodes[target_node]['x']
    target_y = G.nodes[target_node]['y']
    
    def heuristic(node: int, target: int) -> float:
        node_x = G.nodes[node]['x']
        node_y = G.nodes[node]['y']
        return haversine_distance(node_x, node_y, target_x, target_y) * scale
    
    return heuristic


# =============================================================================
# サブグラフ処理
# =============================================================================

def calculate_bounding_box(
    origin: tuple[float, float],
    destination: tuple[float, float],
    margin_ratio: float = 0.2,
) -> dict:
    """バウンディングボックスを計算"""
    lon1, lat1 = origin
    lon2, lat2 = destination
    
    min_lon, max_lon = min(lon1, lon2), max(lon1, lon2)
    min_lat, max_lat = min(lat1, lat2), max(lat1, lat2)
    
    lon_margin = max((max_lon - min_lon) * margin_ratio, 0.005)
    lat_margin = max((max_lat - min_lat) * margin_ratio, 0.005)
    
    return {
        'min_lon': min_lon - lon_margin,
        'max_lon': max_lon + lon_margin,
        'min_lat': min_lat - lat_margin,
        'max_lat': max_lat + lat_margin,
    }


def create_subgraph_view(G: nx.MultiDiGraph, bbox: dict) -> nx.MultiDiGraph:
    """
    サブグラフビューを作成
    
    参照: https://networkx.org/documentation/stable/reference/classes/generated/networkx.classes.graphviews.subgraph_view.html
    """
    min_lon, max_lon = bbox['min_lon'], bbox['max_lon']
    min_lat, max_lat = bbox['min_lat'], bbox['max_lat']
    
    def filter_node(node: int) -> bool:
        x = G.nodes[node].get('x', 0)
        y = G.nodes[node].get('y', 0)
        return min_lon <= x <= max_lon and min_lat <= y <= max_lat
    
    return nx.subgraph_view(G, filter_node=filter_node)


# =============================================================================
# ルート計算サービス
# =============================================================================

class RouteCalculator:
    """
    ルート計算サービス
    
    最適化:
    1. A*アルゴリズム（Haversineヒューリスティック）
    2. サブグラフ化（バウンディングボックス内のみ探索）
    3. 事前計算（全safetyレベルのエッジの重みと、交差点の情報）
    
    Attributes:
        graph: 道路グラフ
        parkings: 駐輪場リスト
        PRECOMPUTED_LEVELS: 事前計算するsafetyレベル
        BICYCLE_SPEED: 自転車速度（m/s）
        WALK_SPEED: 徒歩速度（m/s）
    """
    
    PRECOMPUTED_LEVELS = [1, 2, 3, 4, 5]
    BICYCLE_SPEED = 4.17  # 時速15km
    WALK_SPEED = 1.4      # 時速5km
    
    def __init__(self, graph: nx.MultiDiGraph, parkings: list[Parking] = None):
        """初期化"""
        self.graph = graph
        self.parkings = parkings or []
        self._precompute_edge_costs()
        self._precompute_intersections()
        
        print(f"RouteCalculator initialized:")
        print(f"  - Nodes: {len(graph.nodes):,}")
        print(f"  - Edges: {len(graph.edges):,}")
        print(f"  - Parkings: {len(self.parkings)}")
    
    def _precompute_edge_costs(self):
        """全エッジの走りにくさと、safetyレベルごとの重みを事前計算"""
        print("Precomputing edge costs...")
        for _, _, data in self.graph.edges(data=True):
            length = data.get('length', 10)
            difficulty = WeightCalculator.get_difficulty(
                data.get('highway'), data.get('is_safe', False), data.get('access')
            )
            data['difficulty'] = difficulty
            for safety in self.PRECOMPUTED_LEVELS:
                data[f'cost_{safety}'] = length * WeightCalculator.get_factor(difficulty, safety)

        print(f"  -> Precomputed {len(self.PRECOMPUTED_LEVELS)} levels")

    def _precompute_intersections(self):
        """交差点の判定に使う、エッジとノードの情報を事前計算"""
        # (u, v) -> 道路の大きさ
        self._edge_class: dict[tuple[int, int], int] = {}
        # ノード -> そこにつながる最も大きな道路
        self._node_class: dict[int, int] = {}
        for u, v, data in self.graph.edges(data=True):
            road_class = max(
                (ROAD_CLASS.get(_base_highway(h), MINOR_ROAD)
                 for h in _as_list(data.get('highway'))),
                default=MINOR_ROAD,
            )
            self._edge_class[u, v] = min(road_class, self._edge_class.get((u, v), road_class))
            for node in (u, v):
                self._node_class[node] = max(road_class, self._node_class.get(node, MINOR_ROAD))

        # 3方向以上につながるノードだけを交差点とみなす（それ以外は道路のカーブや行き止まり）
        self._intersections = {
            node for node in self.graph
            if len(set(self.graph.successors(node)) | set(self.graph.predecessors(node))) >= 3
        }
        self._signals = {
            node for node, highway in self.graph.nodes(data='highway')
            if 'traffic_signals' in _as_list(highway)
        }

    def _get_weight(self, safety: int) -> str:
        """safetyに応じた、事前計算済みの重みの属性名を取得"""
        return f'cost_{WeightCalculator.clamp_safety(safety)}'

    def _turn_type(self, prev_node: int, node: int, next_node: int) -> str:
        """
        ノードでの曲がり方（交差点でなければ、道路のカーブとみなして直進）

        来た道を戻る動きは、交差点でなくてもUターンとして扱う。
        """
        nodes = self.graph.nodes
        prev, curr, nxt = nodes[prev_node], nodes[node], nodes[next_node]
        bearing_in = calculate_bearing(prev['x'], prev['y'], curr['x'], curr['y'])
        bearing_out = calculate_bearing(curr['x'], curr['y'], nxt['x'], nxt['y'])
        turn_type = classify_turn_with_direction(
            calculate_turn_angle(bearing_in, bearing_out), bearing_in, bearing_out
        )
        if node not in self._intersections and turn_type != 'uturn':
            return 'straight'
        return turn_type

    def _intersection_cost(
        self, prev_node: int, node: int, next_node: int, strength: float
    ) -> float:
        """
        ノードを通過するコスト（メートル相当）

        曲がるコストに、信号待ちと、信号の無い交差点の危険を足す。
        strength は安全度に応じた効き具合で、危険のコストだけに掛ける。
        """
        turn_type = self._turn_type(prev_node, node, next_node)
        cost = get_turn_cost(turn_type)
        is_right_turn = turn_type in ('slight_right', 'right', 'sharp_right')

        if node in self._signals:
            return cost + SIGNAL_COST + (TWO_STAGE_RIGHT_TURN_COST if is_right_turn else 0)
        if node not in self._intersections:
            return cost

        node_class = self._node_class[node]
        if node_class < MEDIUM_ROAD:
            return cost + SMALL_INTERSECTION_COST * strength
        if turn_type == 'straight' and self._edge_class[prev_node, node] < MEDIUM_ROAD:
            return cost + UNSIGNALED_CROSSING_COST[node_class] * strength
        if is_right_turn and node_class >= MAJOR_ROAD:
            return cost + UNSIGNALED_RIGHT_TURN_COST * strength
        return cost

    def _find_nearest_node(self, lon: float, lat: float, graph: nx.MultiDiGraph = None) -> int:
        """
        座標から最寄りノードを検索（NumPyベクトル化による高速化）

        Args:
            lon: 経度
            lat: 緯度
            graph: 検索対象グラフ（Noneの場合はself.graphを使用）

        Returns:
            最寄りノードのID
        """
        G = graph if graph is not None else self.graph

        # ノードIDと座標を配列に変換
        nodes = list(G.nodes())
        coords = np.array([[G.nodes[n].get('x', 0), G.nodes[n].get('y', 0)] for n in nodes])

        # ベクトル化されたHaversine距離計算
        target = np.array([lon, lat])

        # 緯度経度をラジアンに変換
        coords_rad = np.radians(coords)
        target_rad = np.radians(target)

        # Haversine公式（ベクトル化）
        dlat = coords_rad[:, 1] - target_rad[1]
        dlon = coords_rad[:, 0] - target_rad[0]

        a = (np.sin(dlat / 2) ** 2 +
             np.cos(target_rad[1]) * np.cos(coords_rad[:, 1]) * np.sin(dlon / 2) ** 2)
        distances = 2 * np.arctan2(np.sqrt(a), np.sqrt(1 - a))

        # 最小距離のインデックスを取得
        nearest_idx = np.argmin(distances)
        return nodes[nearest_idx]
    
    def _find_path_astar(
        self,
        graph: nx.MultiDiGraph,
        orig_node: int,
        dest_node: int,
        safety: int,
    ) -> list[int]:
        """A*アルゴリズムでルート探索（交差点のコストなし）"""
        heuristic = create_heuristic(
            graph, dest_node, scale=WeightCalculator.get_min_factor(safety)
        )
        return nx.astar_path(
            graph,
            source=orig_node,
            target=dest_node,
            heuristic=heuristic,
            weight=self._get_weight(safety),
        )

    def _find_path_astar_with_turns(
        self,
        graph: nx.MultiDiGraph,
        orig_node: int,
        dest_node: int,
        safety: int,
    ) -> list[int]:
        """
        ターンコストを考慮したカスタムA*アルゴリズム

        非エンジニア向け解説:
            通常のルート探索は「距離」だけを見るが、
            このメソッドは「曲がるコスト」も考慮する。
            特に右折は高コスト（危険）なので、
            「少し遠回りでも左折や直進を優先」するルートを見つける。

        仕組み:
            1. 優先度キュー（行きたい順に並べたリスト）で探索
            2. 各状態は (現在ノード, 前のノード) で表現
            3. 次のノードに進む際、ターンコストを計算して追加

        Args:
            graph: 道路グラフ
            orig_node: 出発ノード
            dest_node: 目的ノード
            safety: 安全度（1-5）

        Returns:
            ノードIDのリスト（ルート）
        """
        # 見積もりが実際のコストを超えないように、最も走りやすい道の係数を掛ける
        # 参照: https://networkx.org/documentation/stable/reference/algorithms/generated/networkx.algorithms.shortest_paths.astar.astar_path.html
        estimate = create_heuristic(
            graph, dest_node, scale=WeightCalculator.get_min_factor(safety)
        )

        def heuristic(node: int) -> float:
            return estimate(node, dest_node)

        weight = self._get_weight(safety)
        strength = WeightCalculator.get_strength(safety)

        # 優先度キュー: (推定コスト, 現在コスト, 現在ノード, 前のノード, 経路)
        # heapqは最小値を先頭に保つデータ構造
        start_state = (heuristic(orig_node), 0.0, orig_node, None, [orig_node])
        open_set = [start_state]

        # 訪問済み状態: (ノード, 前のノード) -> 最小コスト
        # 同じ場所でも「どこから来たか」が違えば別の状態として扱う
        visited = {}

        while open_set:
            # コスト最小の状態を取り出す
            estimated_cost, current_cost, current_node, prev_node, path = heapq.heappop(open_set)

            # 目的地に到達
            if current_node == dest_node:
                return path

            # 状態キー（ノードと前のノードの組み合わせ）
            state_key = (current_node, prev_node)

            # 既により低コストで訪問済みならスキップ
            if state_key in visited and visited[state_key] <= current_cost:
                continue
            visited[state_key] = current_cost

            # 隣接ノードを探索
            for next_node in graph.successors(current_node):
                # 前のノードに戻らない（Uターン回避の補助）
                if next_node == prev_node:
                    continue

                # エッジデータを取得（複数エッジがある場合は最小コストを選択）
                edge_data_dict = graph.get_edge_data(current_node, next_node)
                if not edge_data_dict:
                    continue

                # 最小コストのエッジを選択
                best_edge_cost = min(data[weight] for data in edge_data_dict.values())

                # 交差点のコストを計算（出発地では不要）
                intersection_cost = 0.0
                if prev_node is not None:
                    intersection_cost = self._intersection_cost(
                        prev_node, current_node, next_node, strength
                    )

                # 合計コスト
                new_cost = current_cost + best_edge_cost + intersection_cost

                # 新しい状態
                next_state_key = (next_node, current_node)
                if next_state_key not in visited or visited[next_state_key] > new_cost:
                    new_estimated = new_cost + heuristic(next_node)
                    new_state = (new_estimated, new_cost, next_node, current_node, path + [next_node])
                    heapq.heappush(open_set, new_state)

        # 経路が見つからない
        raise nx.NetworkXNoPath(f"No path from {orig_node} to {dest_node}")
    
    def _find_route(
        self,
        origin: tuple[float, float],
        destination: tuple[float, float],
        safety: int,
        use_turn_costs: bool = True,
    ) -> list[int]:
        """
        A*アルゴリズムでルート探索（全グラフを対象）

        Args:
            origin: 出発地 (経度, 緯度)
            destination: 目的地 (経度, 緯度)
            safety: 安全度 (1-5)
            use_turn_costs: ターンコストを考慮するか（デフォルト: True）

        Returns:
            ノードIDのリスト

        非エンジニア向け解説:
            use_turn_costs=True なら「曲がりにくいルート」を優先
            use_turn_costs=False なら「距離優先」（従来の動作）
        """
        orig_node = self._find_nearest_node(origin[0], origin[1])
        dest_node = self._find_nearest_node(destination[0], destination[1])

        if use_turn_costs:
            # ターンコスト考慮版のカスタムA*
            return self._find_path_astar_with_turns(
                self.graph, orig_node, dest_node, safety
            )
        else:
            # 従来のA*（ターンコストなし）
            return self._find_path_astar(self.graph, orig_node, dest_node, safety)

    def _find_walk_route(
        self,
        origin: tuple[float, float],
        destination: tuple[float, float],
    ) -> list[int]:
        """
        A*アルゴリズムで徒歩ルート探索（距離最優先）

        安全度を考慮しない最短距離ルート。
        A*アルゴリズム（Haversineヒューリスティック）を使用して
        目的地方向への探索を優先し、ダイクストラ法より高速に計算。

        Args:
            origin: 出発地 (経度, 緯度)
            destination: 目的地 (経度, 緯度)

        Returns:
            ノードIDのリスト
        """
        orig_node = self._find_nearest_node(origin[0], origin[1])
        dest_node = self._find_nearest_node(destination[0], destination[1])

        # A*アルゴリズムで最短経路を探索（ヒューリスティックあり）
        try:
            heuristic = create_heuristic(self.graph, dest_node)
            return nx.astar_path(
                self.graph,
                source=orig_node,
                target=dest_node,
                heuristic=heuristic,
                weight='length'
            )
        except nx.NetworkXNoPath:
            raise ValueError(f"No path found between origin and destination")
    
    def _calculate_route_info(self, route: list[int], safety: int = 3) -> RouteResult:
        """
        ルートの詳細情報を計算

        非エンジニア向け解説:
            ルートが決まった後、以下の情報を計算する：
            - 総距離
            - 安全な道の距離
            - 走りやすさのスコア（道の種類ごとの走りやすさを距離で平均）
            - 曲がった回数（右折・左折それぞれ）
        """
        weight = self._get_weight(safety)
        coordinates = []
        total_distance = 0.0
        safe_distance = 0.0
        normal_distance = 0.0
        score_distance = 0.0  # 走りやすさ × 距離

        # ターン統計
        turn_count = 0
        right_turn_count = 0
        left_turn_count = 0

        for node in route:
            x = self.graph.nodes[node]['x']
            y = self.graph.nodes[node]['y']
            coordinates.append([x, y])

        # GeoJSON LineStringは最低2点必要
        # 空や1点のみの場合は適切に処理
        if len(coordinates) == 0:
            coordinates = [[0.0, 0.0], [0.0, 0.0]]
        elif len(coordinates) == 1:
            coordinates = [coordinates[0], coordinates[0].copy()]

        for u, v in zip(route[:-1], route[1:]):
            edge_data = self.graph.get_edge_data(u, v)
            if edge_data:
                # 並行する道がある場合は、探索と同じく最小コストの道を選ぶ
                data = min(edge_data.values(), key=lambda d: d[weight])
                length = data.get('length', 0)

                total_distance += length
                score_distance += length * WeightCalculator.get_comfort_score(data['difficulty'])
                if data.get('is_safe', False):
                    safe_distance += length
                else:
                    normal_distance += length

        # ターン統計を計算（3ノード以上の場合）
        if len(route) >= 3:
            for i in range(1, len(route) - 1):
                turn_type = self._turn_type(route[i - 1], route[i], route[i + 1])

                # ターン統計を更新
                if turn_type != 'straight':
                    turn_count += 1
                    if 'right' in turn_type:
                        right_turn_count += 1
                    elif 'left' in turn_type:
                        left_turn_count += 1

        safety_score = (score_distance / total_distance) if total_distance > 0 else 5.0
        duration = total_distance / self.BICYCLE_SPEED

        return RouteResult(
            nodes=route,
            coordinates=coordinates,
            distance=total_distance,
            duration=duration,
            safety_score=round(safety_score, 1),
            safe_distance=safe_distance,
            normal_distance=normal_distance,
            turn_count=turn_count,
            right_turn_count=right_turn_count,
            left_turn_count=left_turn_count,
        )

    def _calculate_walk_route_info(self, route: list[int]) -> dict:
        """
        徒歩ルートの詳細情報を計算

        Returns:
            {
                'coordinates': [[lon, lat], ...],
                'distance': 総距離（メートル）,
                'duration': 所要時間（秒）
            }
        """
        coordinates = []
        total_distance = 0.0

        for node in route:
            x = self.graph.nodes[node]['x']
            y = self.graph.nodes[node]['y']
            coordinates.append([x, y])

        # GeoJSON LineStringは最低2点必要
        if len(coordinates) == 0:
            coordinates = [[0.0, 0.0], [0.0, 0.0]]
        elif len(coordinates) == 1:
            coordinates = [coordinates[0], coordinates[0].copy()]

        for u, v in zip(route[:-1], route[1:]):
            edge_data = self.graph.get_edge_data(u, v)
            if edge_data:
                # 複数エッジがある場合は最短を選択
                min_length = float('inf')
                for key, data in edge_data.items():
                    length = data.get('length', 0)
                    if length < min_length:
                        min_length = length

                total_distance += min_length

        # 徒歩速度: 1.4 m/s (時速5km)
        duration = total_distance / self.WALK_SPEED

        return {
            'coordinates': coordinates,
            'distance': total_distance,
            'duration': duration,
        }
    
    # =========================================================================
    # 公開API
    # =========================================================================
    
    def calculate_direct_route(
        self,
        origin: tuple[float, float],
        destination: tuple[float, float],
        safety: int,
        use_turn_costs: bool = True,
    ) -> RouteResult:
        """
        直接ルート計算（UC-2）

        A*アルゴリズムを使用して最適なルートを計算。
        ヒューリスティック（直線距離）により、目的地方向の探索を優先し、
        Dijkstra法と比べて大幅に計算量を削減。

        Args:
            origin: 出発地 (経度, 緯度)
            destination: 目的地 (経度, 緯度)
            safety: 安全度 (1-5)
            use_turn_costs: ターンコストを考慮するか（デフォルト: True）
                - True: 「安全な道」＋「曲がりにくい」を優先
                - False: 従来通り距離優先

        Returns:
            RouteResult

        非エンジニア向け解説:
            この関数を呼ぶと、2地点間の最適な自転車ルートを計算。
            use_turn_costs=True（デフォルト）なら、
            「右折を避ける」「曲がる回数を減らす」ことを考慮したルートになる。
        """
        route = self._find_route(origin, destination, safety, use_turn_costs)
        return self._calculate_route_info(route, safety)
    
    def calculate_route_with_parking(
        self,
        origin: tuple[float, float],
        destination: tuple[float, float],
        safety: int,
    ) -> dict:
        """
        駐輪場経由ルート計算（UC-1）

        自転車ルート（出発地→駐輪場）と徒歩ルート（駐輪場→目的地）を計算。

        Returns:
            {
                'parking': Parking,
                'bicycle_route': RouteResult,
                'walk_route': RouteResult,
                'walk_distance': 徒歩距離（メートル）,
                'walk_duration': 徒歩所要時間（秒）,
                'total_distance': 総距離（メートル）,
                'total_duration': 総所要時間（秒）
            }
        """
        # 距離制限なしで最寄りの駐輪場を検索
        parking = self._find_nearest_parking(destination)
        if parking is None:
            raise ValueError("駐輪場が見つかりません")

        parking_coords = (parking.coordinates[0], parking.coordinates[1])
        bicycle_route = self.calculate_direct_route(origin, parking_coords, safety)

        # 徒歩ルートはA*で探索（道路に沿ったルート）
        try:
            walk_route_nodes = self._find_walk_route(parking_coords, destination)
            walk_route_info = self._calculate_walk_route_info(walk_route_nodes)
        except Exception as e:
            # ルートが見つからない場合は直線距離にフォールバック
            print(f"Walk route not found: {e}. Using haversine distance as fallback.")
            walk_distance = haversine_distance(
                parking_coords[0], parking_coords[1],
                destination[0], destination[1],
            )
            walk_route_info = {
                'coordinates': [list(parking_coords), list(destination)],
                'distance': walk_distance,
                'duration': walk_distance / self.WALK_SPEED,
            }

        return {
            'parking': parking,
            'bicycle_route': bicycle_route,
            'walk_route': walk_route_info,
            'walk_distance': walk_route_info['distance'],
            'walk_duration': walk_route_info['duration'],
            'total_distance': bicycle_route.distance + walk_route_info['distance'],
            'total_duration': bicycle_route.duration + walk_route_info['duration'],
        }
    
    def calculate_share_cycle_route(
        self,
        origin: tuple[float, float],
        destination: tuple[float, float],
        safety: int,
        ports: list[Port],
    ) -> dict:
        """
        シェアサイクルルート計算（UC-3）

        出発地→レンタルポート（徒歩、A*で探索）
        レンタルポート→返却ポート（自転車）
        返却ポート→目的地（徒歩、A*で探索）

        Returns:
            {
                'borrow_port': Port,
                'return_port': Port,
                'walk_to_port_route': 徒歩ルート情報,
                'walk_to_port': 距離（メートル）,
                'bicycle_route': RouteResult,
                'walk_from_port_route': 徒歩ルート情報,
                'walk_from_port': 距離（メートル）,
                'total_distance': 総距離（メートル）,
                'total_duration': 総所要時間（秒）
            }
        """
        borrow_port, return_port = self._find_best_ports(origin, destination, ports)

        if borrow_port is None:
            raise ValueError("空きのあるポートが見つかりません")
        if return_port is None:
            raise ValueError("返却可能なポートが見つかりません")

        borrow_coords = (borrow_port.coordinates[0], borrow_port.coordinates[1])
        return_coords = (return_port.coordinates[0], return_port.coordinates[1])

        # 出発地→レンタルポートの徒歩ルート（A*探索）
        try:
            walk_to_port_nodes = self._find_walk_route(origin, borrow_coords)
            walk_to_port_info = self._calculate_walk_route_info(walk_to_port_nodes)
        except Exception as e:
            # ルートが見つからない場合は2点の座標を直接返す
            print(f"Walk route to port not found: {e}. Using direct coordinates.")
            walk_to_port_info = {
                'coordinates': [list(origin), list(borrow_coords)],
                'distance': haversine_distance(origin[0], origin[1], borrow_coords[0], borrow_coords[1]),
                'duration': 0,
            }

        # レンタルポート→返却ポートの自転車ルート
        bicycle_route = self.calculate_direct_route(borrow_coords, return_coords, safety)

        # 返却ポート→目的地の徒歩ルート（A*探索）
        try:
            walk_from_port_nodes = self._find_walk_route(return_coords, destination)
            walk_from_port_info = self._calculate_walk_route_info(walk_from_port_nodes)
        except Exception as e:
            # ルートが見つからない場合は直線距離にフォールバック
            print(f"Walk route from port not found: {e}. Using haversine distance as fallback.")
            walk_distance = haversine_distance(return_coords[0], return_coords[1], destination[0], destination[1])
            walk_from_port_info = {
                'coordinates': [list(return_coords), list(destination)],
                'distance': walk_distance,
                'duration': walk_distance / self.WALK_SPEED,
            }

        total_walk_distance = walk_to_port_info['distance'] + walk_from_port_info['distance']
        total_walk_duration = walk_to_port_info['duration'] + walk_from_port_info['duration']

        return {
            'borrow_port': borrow_port,
            'return_port': return_port,
            'walk_to_port_route': walk_to_port_info,
            'walk_to_port': walk_to_port_info['distance'],
            'bicycle_route': bicycle_route,
            'walk_from_port_route': walk_from_port_info,
            'walk_from_port': walk_from_port_info['distance'],
            'total_distance': total_walk_distance + bicycle_route.distance,
            'total_duration': total_walk_duration + bicycle_route.duration,
        }
    
    # =========================================================================
    # ヘルパーメソッド
    # =========================================================================
    
    def _find_nearest_parking(self, location: tuple[float, float], max_distance: float = None) -> Optional[Parking]:
        """
        最寄りの駐輪場を検索

        Args:
            location: 基準位置 (経度, 緯度)
            max_distance: 最大距離（メートル）。Noneの場合は距離制限なし

        Returns:
            最寄りの駐輪場、または見つからない場合はNone
        """
        if not self.parkings:
            return None

        nearest = None
        min_dist = float('inf')
        for parking in self.parkings:
            dist = haversine_distance(location[0], location[1], parking.coordinates[0], parking.coordinates[1])
            if dist < min_dist:
                # max_distanceが指定されている場合はチェック
                if max_distance is None or dist <= max_distance:
                    min_dist = dist
                    nearest = parking
        return nearest
    
    def _find_best_ports(
        self,
        origin: tuple[float, float],
        destination: tuple[float, float],
        ports: list[Port],
        min_bikes: int = 1,
        min_docks: int = 1,
    ) -> tuple[Optional[Port], Optional[Port]]:
        """
        最適な借りるポートと返すポートを検索（同じ会社のものを選ぶ）

        borrowとreturnポートは同じoperatorのものを選択して、
        会社を統一したシェアサイクル利用体験を提供する。
        """
        # 1. 借りるポートを探す
        borrow_port = None
        min_dist = float('inf')
        for port in ports:
            if port.bikes_available >= min_bikes:
                dist = haversine_distance(origin[0], origin[1], port.coordinates[0], port.coordinates[1])
                if dist < min_dist:
                    min_dist = dist
                    borrow_port = port

        # borrowポートが見つからない場合は返却ポートも見つけられない
        if borrow_port is None:
            return None, None

        # 2. borrowポートと同じ会社の返すポートを探す
        return_port = None
        min_dist = float('inf')
        for port in ports:
            # 同じ会社で、返却可能なドックがあるポート
            if port.operator == borrow_port.operator and port.docks_available >= min_docks:
                dist = haversine_distance(destination[0], destination[1], port.coordinates[0], port.coordinates[1])
                if dist < min_dist:
                    min_dist = dist
                    return_port = port

        return borrow_port, return_port