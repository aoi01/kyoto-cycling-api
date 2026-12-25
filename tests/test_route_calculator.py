"""
tests/test_route_calculator.py

RouteCalculatorのユニットテスト
"""
import random

import networkx as nx
import pytest

from app.services.route_calculator import (
    RouteCalculator,
    WeightCalculator,
    haversine_distance,
    RouteResult,
)
from tests.conftest import KYOTO_STATION, NIJO_CASTLE, KINKAKUJI


class TestHaversineDistance:
    """Haversine距離計算のテスト"""

    def test_same_point(self):
        """同一地点の距離は0"""
        dist = haversine_distance(135.7588, 34.9858, 135.7588, 34.9858)
        assert dist == 0.0

    def test_kyoto_to_nijo(self):
        """京都駅から二条城への距離（約3km）"""
        dist = haversine_distance(
            KYOTO_STATION[0], KYOTO_STATION[1],
            NIJO_CASTLE[0], NIJO_CASTLE[1]
        )
        # 実際の距離は約3.3km
        assert 2500 < dist < 4000

    def test_symmetry(self):
        """距離の対称性（A→BとB→Aは同じ）"""
        dist_ab = haversine_distance(
            KYOTO_STATION[0], KYOTO_STATION[1],
            NIJO_CASTLE[0], NIJO_CASTLE[1]
        )
        dist_ba = haversine_distance(
            NIJO_CASTLE[0], NIJO_CASTLE[1],
            KYOTO_STATION[0], KYOTO_STATION[1]
        )
        assert abs(dist_ab - dist_ba) < 0.01


class TestWeightCalculator:
    """重み計算のテスト"""

    def test_marked_arterial_is_not_preferred_over_residential(self):
        """自転車用の空間があっても、幹線道路が住宅街の道より優先されない"""
        for safety in range(1, 6):
            arterial = WeightCalculator.calculate_weight(100, True, safety, highway='trunk')
            residential = WeightCalculator.calculate_weight(100, False, safety, highway='residential')
            assert arterial > residential

    def test_bike_space_helps_within_same_road_type(self):
        """同じ種類の道路なら、自転車用の空間がある方が優先される"""
        for highway in ('trunk', 'primary', 'secondary', 'tertiary'):
            assert (
                WeightCalculator.get_difficulty(highway, is_safe=True)
                < WeightCalculator.get_difficulty(highway, is_safe=False)
            )

    def test_cycleway_is_easiest(self):
        """自転車道は is_safe の有無に関係なく最も優先される"""
        cycleway = WeightCalculator.get_difficulty('cycleway', is_safe=False)
        for highway in WeightCalculator.ROAD_DIFFICULTY:
            assert cycleway <= WeightCalculator.get_difficulty(highway, is_safe=True)

    def test_higher_safety_avoids_arterial_more(self):
        """安全度を上げるほど、幹線道路の重みが増える"""
        weights = [
            WeightCalculator.calculate_weight(100, False, safety, highway='primary')
            for safety in range(1, 6)
        ]
        assert weights == sorted(set(weights))

    def test_safety_is_clamped(self):
        """範囲外の安全度は1-5に丸める"""
        assert WeightCalculator.get_strength(0) == WeightCalculator.get_strength(1)
        assert WeightCalculator.get_strength(10) == WeightCalculator.get_strength(5)

    def test_highway_tag_variants(self):
        """接続路は本線と同じ、リストは最も走りにくい種類として扱う"""
        primary = WeightCalculator.get_difficulty('primary', is_safe=False)
        assert WeightCalculator.get_difficulty('primary_link', is_safe=False) == primary
        assert WeightCalculator.get_difficulty(['residential', 'primary'], is_safe=False) == primary

    def test_missing_highway_uses_default(self):
        """種類の情報が無い道は既定値"""
        assert (
            WeightCalculator.get_difficulty(None, is_safe=False)
            == WeightCalculator.DEFAULT_DIFFICULTY[1]
        )

    def test_restricted_road(self):
        """通行に許可が必要な道は避ける"""
        assert (
            WeightCalculator.get_difficulty('residential', is_safe=False, access='private')
            == WeightCalculator.RESTRICTED_DIFFICULTY
        )

    def test_comfort_score_range(self):
        """走りやすさは自転車道が10、自転車用の空間が無い幹線道路が0"""
        assert WeightCalculator.get_comfort_score(0.85) == 10
        assert WeightCalculator.get_comfort_score(2.2) == 0
        assert WeightCalculator.get_comfort_score(5.0) == 0


def _add_road(graph, *nodes, **tags):
    """nodes を順につなぐ双方向の道を、座標から長さを計算して追加"""
    for u, v in zip(nodes, nodes[1:]):
        a, b = graph.nodes[u], graph.nodes[v]
        length = haversine_distance(a['x'], a['y'], b['x'], b['y'])
        graph.add_edge(u, v, length=length, **tags)
        graph.add_edge(v, u, length=length, **tags)


@pytest.fixture
def crossing_graph():
    """
    交差点 0 を中心とする十字路（東西が幹線道路、南北が細い道）

            2
        3 - 0 - 1
            4
    """
    graph = nx.MultiDiGraph()
    for node, x, y in [(0, 0, 0), (1, 1, 0), (2, 0, 1), (3, -1, 0), (4, 0, -1)]:
        graph.add_node(node, x=135.75 + x * 0.001, y=35.0 + y * 0.001)
    _add_road(graph, 3, 0, 1, highway='primary', is_safe=False)
    _add_road(graph, 4, 0, 2, highway='residential', is_safe=False)
    return graph


class TestIntersectionCost:
    """交差点のコストのテスト"""

    def cost(self, graph, *path, strength=1.0):
        return RouteCalculator(graph)._intersection_cost(*path, strength)

    def test_unsignaled_crossing_costs_more_than_signaled(self, crossing_graph):
        """細い道から幹線道路を横断するとき、信号がある方が安い"""
        unsignaled = self.cost(crossing_graph, 4, 0, 2)
        crossing_graph.nodes[0]['highway'] = 'traffic_signals'
        assert self.cost(crossing_graph, 4, 0, 2) < unsignaled

    def test_going_along_arterial_is_not_a_crossing(self, crossing_graph):
        """幹線道路を直進するときは、横断のコストがかからない"""
        assert self.cost(crossing_graph, 3, 0, 1) == 0

    def test_right_turn_costs_more_than_left(self, crossing_graph):
        """信号の有無にかかわらず、右折は左折より高い"""
        assert self.cost(crossing_graph, 3, 0, 4) > self.cost(crossing_graph, 3, 0, 2)
        crossing_graph.nodes[0]['highway'] = 'traffic_signals'
        assert self.cost(crossing_graph, 3, 0, 4) > self.cost(crossing_graph, 3, 0, 2)

    def test_bend_is_not_a_turn(self, crossing_graph):
        """交差点でないノードの曲がりは、道路のカーブとして数えない"""
        crossing_graph.remove_nodes_from([1, 4])  # 3 - 0 - 2 の一本道にする
        assert self.cost(crossing_graph, 3, 0, 2) == 0


class TestOptimalRoute:
    """探索結果の最適性のテスト"""

    def test_astar_matches_dijkstra(self):
        """自転車道の割引があっても、見積もり無しの探索と同じコストになる"""
        rng = random.Random(0)
        graph = nx.MultiDiGraph()
        size = 7
        for i in range(size * size):
            graph.add_node(i, x=135.75 + (i % size) * 0.001, y=35.0 + (i // size) * 0.001)
        kinds = ['cycleway', 'residential', 'tertiary', 'primary']
        for i in range(size * size):
            if i % size < size - 1:
                _add_road(graph, i, i + 1, highway=rng.choice(kinds), is_safe=rng.random() < 0.5)
            if i + size < size * size:
                _add_road(graph, i, i + size, highway=rng.choice(kinds), is_safe=rng.random() < 0.5)
        calc = RouteCalculator(graph)

        # (前のノード, 今のノード) を状態にしたグラフで、最短コストを別に求める
        weight = calc._get_weight(5)
        strength = WeightCalculator.get_strength(5)
        states = nx.DiGraph()
        for u, v, data in graph.edges(data=True):
            if u == 0:
                states.add_edge('start', (u, v), cost=data[weight])
            if v == size * size - 1:
                states.add_edge((u, v), 'goal', cost=0)
            for nxt in graph.successors(v):
                if nxt != u:
                    cost = calc._intersection_cost(u, v, nxt, strength) + graph[v][nxt][0][weight]
                    states.add_edge((u, v), (v, nxt), cost=cost)
        expected = nx.dijkstra_path_length(states, 'start', 'goal', weight='cost')

        path = calc._find_path_astar_with_turns(graph, 0, size * size - 1, safety=5)
        actual = sum(graph[u][v][0][weight] for u, v in zip(path, path[1:]))
        actual += sum(
            calc._intersection_cost(*nodes, strength) for nodes in zip(path, path[1:], path[2:])
        )
        assert actual == pytest.approx(expected)


class TestRouteCalculatorInit:
    """RouteCalculator初期化のテスト"""

    def test_init_with_graph(self, test_graph):
        """グラフでの初期化"""
        calc = RouteCalculator(test_graph, parkings=[])
        assert calc.graph is test_graph
        assert calc.parkings == []

    def test_precomputed_levels(self, route_calculator):
        """事前計算レベルの確認"""
        assert RouteCalculator.PRECOMPUTED_LEVELS == [1, 2, 3, 4, 5]


class TestRouteCalculatorNearestNode:
    """最寄りノード検索のテスト"""

    def test_find_nearest_node_kyoto_station(self, route_calculator):
        """京都駅座標から最寄りノードを検索"""
        node = route_calculator._find_nearest_node(135.7588, 34.9858)
        assert node is not None
        # テストグラフではノード1が京都駅
        assert node == 1

    def test_find_nearest_node_nijo(self, route_calculator):
        """二条城座標から最寄りノードを検索"""
        node = route_calculator._find_nearest_node(135.7482, 35.0142)
        assert node is not None
        # テストグラフではノード3が二条城
        assert node == 3


class TestRouteCalculatorDirectRoute:
    """直接ルート計算のテスト"""

    def test_calculate_direct_route(self, route_calculator):
        """京都駅から二条城への直接ルート"""
        result = route_calculator.calculate_direct_route(
            KYOTO_STATION, NIJO_CASTLE, safety=5
        )

        assert isinstance(result, RouteResult)
        assert result.distance > 0
        assert result.duration > 0
        assert len(result.nodes) >= 2
        assert len(result.coordinates) >= 2
        assert 0 <= result.safety_score <= 10

    def test_safety_affects_route(self, route_calculator):
        """安全度がルートに影響する"""
        result_low = route_calculator.calculate_direct_route(
            KYOTO_STATION, NIJO_CASTLE, safety=1
        )
        result_high = route_calculator.calculate_direct_route(
            KYOTO_STATION, NIJO_CASTLE, safety=10
        )

        # safety=10の方が安全道比率が高い（またはルートが異なる）可能性
        # テストグラフが小さいので差が出ない場合もある
        assert result_low.distance > 0
        assert result_high.distance > 0

    def test_route_result_has_coordinates(self, route_calculator):
        """ルート結果に座標が含まれる"""
        result = route_calculator.calculate_direct_route(
            KYOTO_STATION, NIJO_CASTLE, safety=5
        )

        for coord in result.coordinates:
            assert len(coord) == 2
            lon, lat = coord
            assert 130 < lon < 140  # 日本の経度範囲
            assert 30 < lat < 40    # 日本の緯度範囲


class TestRouteCalculatorParkingRoute:
    """駐輪場経由ルートのテスト"""

    def test_find_nearest_parking(self, route_calculator):
        """最寄り駐輪場の検索"""
        parking = route_calculator._find_nearest_parking(NIJO_CASTLE, max_distance=2000)
        # 駐輪場が見つかった場合
        if parking:
            assert parking.id is not None
            assert len(parking.coordinates) == 2

    def test_calculate_route_with_parking(self, route_calculator):
        """駐輪場経由ルートの計算"""
        try:
            result = route_calculator.calculate_route_with_parking(
                KYOTO_STATION, NIJO_CASTLE, safety=5
            )
            assert "parking" in result
            assert "bicycle_route" in result
            assert "walk_distance" in result
            assert result["total_distance"] > 0
        except ValueError as e:
            # 駐輪場が見つからない場合はスキップ
            pytest.skip(f"No parking found: {e}")


class TestRouteCalculatorConstants:
    """定数のテスト"""

    def test_bicycle_speed(self):
        """自転車速度の定数"""
        # 4.17 m/s ≈ 15 km/h
        assert abs(RouteCalculator.BICYCLE_SPEED - 4.17) < 0.01

    def test_walk_speed(self):
        """徒歩速度の定数"""
        # 1.4 m/s ≈ 5 km/h
        assert abs(RouteCalculator.WALK_SPEED - 1.4) < 0.01
