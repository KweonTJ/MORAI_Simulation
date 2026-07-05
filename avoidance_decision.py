#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import numpy as np

from math import sqrt
from std_msgs.msg import Bool, Float32
from geometry_msgs.msg import PointStamped
from nav_msgs.msg import Path, Odometry
from tf.transformations import euler_from_quaternion


class ObstacleDecisionNode:
    def __init__(self):
        rospy.init_node("avoidance_decision")

        # -----------------------------
        # Parameters
        # -----------------------------
        self.obstacle_topic    = rospy.get_param("~obstacle_topic", "/confirmed_obstacle_positions")
        self.global_path_topic = rospy.get_param("~global_path_topic", "/global_path")
        self.odom_topic        = rospy.get_param("~odom_topic", "/odom")
        self.path_check_width  = rospy.get_param("~path_check_width", 1.2)
        # ★ 구조 변경: 트리거/복귀 거리 판단은 제어기로 이관됨
        #    디시전은 이 거리 안의 장애물만 "경로 위인지" 검사해서 좌표를 넘김
        self.max_check_distance = rospy.get_param("~max_check_distance", 15.0)
        self.obstacle_timeout  = rospy.get_param("~obstacle_timeout", 0.5)
        self.decision_rate     = rospy.get_param("~decision_rate", 30.0)
        self.enable_log        = rospy.get_param("~enable_log", True)
        # ★ 라이다 장착 오프셋: base_to_lidar static_transform_publisher args와 동일값 유지
        self.lidar_offset_x    = rospy.get_param("~lidar_offset_x", 0.35)
        self.lidar_offset_y    = rospy.get_param("~lidar_offset_y", 0.0)

        # -----------------------------
        # Variables
        # -----------------------------
        self.path = Path()
        self.is_path = False

        self.ego_x   = 0.0
        self.ego_y   = 0.0
        self.ego_yaw = 0.0
        self.is_odom = False

        self.obstacles_map = []

        # -----------------------------
        # Subscribers
        # -----------------------------
        rospy.Subscriber(self.obstacle_topic,    PointStamped, self.obstacle_callback,    queue_size=10)
        rospy.Subscriber(self.odom_topic,        Odometry,     self.odom_callback,        queue_size=1)
        rospy.Subscriber(self.global_path_topic, Path,         self.global_path_callback, queue_size=1)

        # -----------------------------
        # Publishers
        # ★ 구조 변경: avoidance_trigger / return_to_path 삭제
        #    제어기가 좌표를 받아서 트리거 거리와 복귀 시점을 직접 판단함
        # -----------------------------
        self.obstacle_on_path_pub      = rospy.Publisher("/obstacle_on_path",      Bool,         queue_size=1)
        self.obstacle_distance_pub     = rospy.Publisher("/obstacle_distance",     Float32,      queue_size=1)
        self.obstacle_position_map_pub = rospy.Publisher("/obstacle_position_map", PointStamped, queue_size=1)

        rospy.loginfo("[avoidance_decision] Started (좌표 전달 모드: 거리 판단은 제어기 담당)")
        rospy.loginfo("[avoidance_decision] obstacle_topic : %s", self.obstacle_topic)
        rospy.loginfo("[avoidance_decision] global_path    : %s", self.global_path_topic)
        rospy.loginfo("[avoidance_decision] odom_topic     : %s", self.odom_topic)

        self.main_loop()

    # ★ 글로벌 패스: 처음 한 번만 저장
    def global_path_callback(self, msg):
        if not self.is_path and len(msg.poses) > 0:
            self.path = msg
            self.is_path = True
            rospy.loginfo("[avoidance_decision] global_path received: %d points", len(self.path.poses))

    def obstacle_callback(self, msg):
        obs = PointStamped()
        obs.header       = msg.header
        obs.header.stamp = rospy.Time.now()

        if msg.header.frame_id in ("map", "odom"):
            # 이미 절대 좌표 -> 그대로 사용
            obs.point = msg.point
        else:
            # Lidar3D-2 또는 base_link 프레임 -> map 변환
            if not self.is_odom:
                return
            lx = msg.point.x + self.lidar_offset_x
            ly = msg.point.y + self.lidar_offset_y
            cos_y = np.cos(self.ego_yaw)
            sin_y = np.sin(self.ego_yaw)
            obs.point.x = cos_y * lx - sin_y * ly + self.ego_x
            obs.point.y = sin_y * lx + cos_y * ly + self.ego_y
            obs.point.z = msg.point.z

        # ★ 구조 변경: 여기서 바로 좌표를 발행하지 않음!
        #    제어기가 /obstacle_position_map으로 트리거하므로,
        #    "경로 위로 확정된" 장애물만 decide()에서 골라서 발행해야 함
        #    (원시 좌표를 다 쏘면 경로 밖 장애물에도 제어기가 반응해버림)
        self.obstacles_map.append({
            "point": obs,
            "stamp": rospy.Time.now()
        })

    def odom_callback(self, msg):
        self.ego_x = msg.pose.pose.position.x
        self.ego_y = msg.pose.pose.position.y
        q = msg.pose.pose.orientation
        _, _, self.ego_yaw = euler_from_quaternion([q.x, q.y, q.z, q.w])
        self.is_odom = True

    def remove_old_obstacles(self):
        now = rospy.Time.now()
        self.obstacles_map = [
            obs for obs in self.obstacles_map
            if (now - obs["stamp"]).to_sec() <= self.obstacle_timeout
        ]

    def calc_distance_from_ego(self, obs_point):
        dx = obs_point.x - self.ego_x
        dy = obs_point.y - self.ego_y
        return sqrt(dx * dx + dy * dy)

    def is_behind_ego_local(self, obs_point):
        # 차량 로컬 좌표계 기준 차량 뒤쪽(x < 0)에 있는지 단순 판단
        dx = obs_point.x - self.ego_x
        dy = obs_point.y - self.ego_y
        local_x = dx * np.cos(self.ego_yaw) + dy * np.sin(self.ego_yaw)
        return local_x < 0.0

    # ★ 성능 개선: 경로 전체가 아니라 ego 근처 인덱스 윈도우만 검사
    #    기존엔 매 장애물마다 전체 poses를 순회 -> 경로가 길면 30Hz에서 부담
    #    ego 최근접 인덱스를 한 번 찾고, 그 주변 윈도우만 봄
    def find_nearest_path_index(self):
        if not self.is_path or len(self.path.poses) == 0:
            return -1
        if hasattr(self, "prev_path_idx") and self.prev_path_idx >= 0:
            lo = max(0, self.prev_path_idx - 30)
            hi = min(len(self.path.poses), self.prev_path_idx + 60)
        else:
            lo = 0
            hi = len(self.path.poses)
        best_i = -1
        best_d = float("inf")
        for i in range(lo, hi):
            px = self.path.poses[i].pose.position.x
            py = self.path.poses[i].pose.position.y
            d = (px - self.ego_x) ** 2 + (py - self.ego_y) ** 2
            if d < best_d:
                best_d = d
                best_i = i
        self.prev_path_idx = best_i
        return best_i

    def calc_min_distance_to_path(self, obs_point):
        # ★ ego 최근접 인덱스 기준 전방 윈도우만 검사 (전체 순회 제거)
        if not self.is_path or len(self.path.poses) == 0:
            return float("inf")
        base_i = self.prev_path_idx if hasattr(self, "prev_path_idx") and self.prev_path_idx >= 0 else 0
        lo = max(0, base_i - 5)
        hi = min(len(self.path.poses), base_i + 120)
        min_dist = float("inf")
        for i in range(lo, hi):
            px = self.path.poses[i].pose.position.x
            py = self.path.poses[i].pose.position.y
            dx = px - obs_point.x
            dy = py - obs_point.y
            dist = sqrt(dx * dx + dy * dy)
            if dist < min_dist:
                min_dist = dist
        return min_dist

    def decide(self):
        self.remove_old_obstacles()

        obstacle_on_path      = False
        nearest_distance      = float("inf")
        nearest_path_distance = float("inf")
        nearest_on_path_point = None   # ★ 경로 위로 확정된 가장 가까운 장애물 좌표 (제어기로 넘길 값)

        if not self.is_path or not self.is_odom:
            self.publish_result(False, float("inf"))
            return

        # ★ ego 최근접 경로 인덱스 1회 갱신 (아래 거리 계산들이 이걸 씀)
        self.find_nearest_path_index()

        # 실시간 장애물 체크 루프: 전방 + 검사 거리 이내 + 경로 위인 것 중 가장 가까운 것 선정
        for obs in self.obstacles_map:
            obs_point = obs["point"].point
            if self.is_behind_ego_local(obs_point):
                continue
            distance_from_ego = self.calc_distance_from_ego(obs_point)
            if distance_from_ego > self.max_check_distance:
                continue
            min_path_dist = self.calc_min_distance_to_path(obs_point)
            if min_path_dist <= self.path_check_width:
                obstacle_on_path = True
                if distance_from_ego < nearest_distance:
                    nearest_distance      = distance_from_ego
                    nearest_path_distance = min_path_dist
                    nearest_on_path_point = obs_point

        # ★ 경로 위 장애물 좌표 발행: 제어기가 이걸 받아 트리거 거리/복귀 시점을 직접 판단
        if nearest_on_path_point is not None:
            ps = PointStamped()
            ps.header.stamp    = rospy.Time.now()
            ps.header.frame_id = "map"
            ps.point.x = nearest_on_path_point.x
            ps.point.y = nearest_on_path_point.y
            ps.point.z = nearest_on_path_point.z
            self.obstacle_position_map_pub.publish(ps)

        self.publish_result(obstacle_on_path, nearest_distance)

        # ★ 로그: 경로 위 장애물이 있을 때만 출력 (평상시엔 조용, 터미널 클리어 없음)
        if self.enable_log and obstacle_on_path:
            self.print_log(obstacle_on_path, nearest_distance, nearest_path_distance)

    def publish_result(self, obstacle_on_path, obstacle_distance):
        msg1 = Bool(); msg1.data = obstacle_on_path
        self.obstacle_on_path_pub.publish(msg1)
        msg2 = Float32()
        msg2.data = -1.0 if obstacle_distance == float("inf") else obstacle_distance
        self.obstacle_distance_pub.publish(msg2)

    def state_text(self, value):
        return "ON" if value else "OFF"

    def print_log(self, obstacle_on_path, nearest_distance, nearest_path_distance):
        d_text = "None" if nearest_distance      == float("inf") else f"{nearest_distance:.2f} m"
        p_text = "None" if nearest_path_distance == float("inf") else f"{nearest_path_distance:.2f} m"
        log_msg = (
            "\n========== Obstacle Decision ==========\n"
            f"obstacles             : {len(self.obstacles_map)}\n"
            f"obstacle_on_path      : {self.state_text(obstacle_on_path)}\n"
            f"nearest_distance      : {d_text}\n"
            f"nearest_path_distance : {p_text}\n"
            "======================================="
        )
        rospy.loginfo_throttle(0.5, log_msg)

    def main_loop(self):
        rate = rospy.Rate(self.decision_rate)
        while not rospy.is_shutdown():
            self.decide()
            rate.sleep()


if __name__ == "__main__":
    try:
        ObstacleDecisionNode()
    except rospy.ROSInterruptException:
        pass
