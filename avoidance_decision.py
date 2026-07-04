#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import numpy as np

from math import sqrt
from std_msgs.msg import Bool, Float32
from geometry_msgs.msg import PointStamped, PoseStamped
from nav_msgs.msg import Path, Odometry
from tf.transformations import euler_from_quaternion


class ObstacleDecisionNode:
    def __init__(self):
        rospy.init_node("avoidance_decision")

        # -----------------------------
        # Parameters
        # -----------------------------
        self.obstacle_topic            = rospy.get_param("~obstacle_topic", "/confirmed_obstacle_positions")
        self.global_path_topic         = rospy.get_param("~global_path_topic", "/global_path")
        self.odom_topic                = rospy.get_param("~odom_topic", "/odom")
        self.path_check_width          = rospy.get_param("~path_check_width", 1.2)
        self.avoidance_start_distance  = rospy.get_param("~avoidance_start_distance", 5.7)
        self.return_clear_distance     = rospy.get_param("~return_clear_distance", 15.0)
        self.obstacle_timeout          = rospy.get_param("~obstacle_timeout", 0.5)
        self.decision_rate             = rospy.get_param("~decision_rate", 30.0)
        self.enable_log                = rospy.get_param("~enable_log", True)
        # ★ 라이다 장착 오프셋: base_to_lidar static_transform_publisher args와 동일값 유지
        self.lidar_offset_x            = rospy.get_param("~lidar_offset_x", 0.35)
        self.lidar_offset_y            = rospy.get_param("~lidar_offset_y", 0.0)

        # -----------------------------
        # Variables
        # -----------------------------
        self.path = Path()
        self.is_path = False

        self.ego_x   = 0.0
        self.ego_y   = 0.0
        self.ego_yaw = 0.0
        self.is_odom = False

        self.obstacles_map            = []
        self.nearest_obstacle_distance = float("inf")

        # -----------------------------
        # Subscribers
        # -----------------------------
        rospy.Subscriber(self.obstacle_topic,      PointStamped, self.obstacle_callback,    queue_size=10)
        rospy.Subscriber(self.odom_topic,          Odometry,     self.odom_callback,        queue_size=1)
        rospy.Subscriber(self.global_path_topic,   Path,         self.global_path_callback, queue_size=1)

        # -----------------------------
        # Publishers
        # -----------------------------
        self.obstacle_on_path_pub      = rospy.Publisher("/obstacle_on_path",       Bool,         queue_size=1)
        self.avoidance_trigger_pub     = rospy.Publisher("/avoidance_trigger",      Bool,         queue_size=1)
        self.return_to_path_pub        = rospy.Publisher("/return_to_path",         Bool,         queue_size=1)
        self.obstacle_distance_pub     = rospy.Publisher("/obstacle_distance",      Float32,      queue_size=1)
        self.obstacle_position_map_pub = rospy.Publisher("/obstacle_position_map",  PointStamped, queue_size=10)

        rospy.loginfo("[avoidance_decision] Started")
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

        self.obstacles_map.append({
            "point": obs,
            "stamp": rospy.Time.now()
        })
        self.obstacle_position_map_pub.publish(obs)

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

    def calc_min_distance_to_path(self, obs_point, max_check_distance):
        if not self.is_path or len(self.path.poses) == 0:
            return float("inf")
        min_dist = float("inf")
        for pose in self.path.poses:
            path_x = pose.pose.position.x
            path_y = pose.pose.position.y
            if sqrt((path_x - self.ego_x)**2 + (path_y - self.ego_y)**2) > max_check_distance:
                continue
            dx   = path_x - obs_point.x
            dy   = path_y - obs_point.y
            dist = sqrt(dx * dx + dy * dy)
            if dist < min_dist:
                min_dist = dist
        return min_dist

    def decide(self):
        self.remove_old_obstacles()

        obstacle_on_path  = False
        avoidance_trigger = False
        return_to_path    = False
        nearest_distance      = float("inf")
        nearest_path_distance = float("inf")

        if not self.is_path or not self.is_odom:
            self.publish_result(False, False, False, float("inf"))
            if self.enable_log:
                self.print_log(False, False, False, float("inf"), float("inf"))
            return

        max_check_distance = max(self.avoidance_start_distance, self.return_clear_distance)

        # 1단계: 실시간 장애물 체크 루프
        for obs in self.obstacles_map:
            obs_point = obs["point"].point
            if self.is_behind_ego_local(obs_point):
                continue
            distance_from_ego = self.calc_distance_from_ego(obs_point)
            if distance_from_ego > max_check_distance:
                continue
            min_path_dist = self.calc_min_distance_to_path(obs_point, max_check_distance)
            if distance_from_ego < nearest_distance:
                nearest_distance      = distance_from_ego
                nearest_path_distance = min_path_dist
            if min_path_dist <= self.path_check_width:
                obstacle_on_path = True
                if distance_from_ego <= self.avoidance_start_distance:
                    avoidance_trigger = True

        # 2단계: 복귀 판단 (★ 사용자님 아이디어 반영: 경로 위에 없으면 무조건 리턴 ON!)
        if not obstacle_on_path:
            return_to_path = True
        else:
            return_to_path = False

        self.nearest_obstacle_distance = nearest_distance
        self.publish_result(obstacle_on_path, avoidance_trigger, return_to_path, nearest_distance)
        if self.enable_log:
            self.print_log(obstacle_on_path, avoidance_trigger, return_to_path, nearest_distance, nearest_path_distance)

    def publish_result(self, obstacle_on_path, avoidance_trigger, return_to_path, obstacle_distance):
        msg1 = Bool(); msg1.data = obstacle_on_path
        self.obstacle_on_path_pub.publish(msg1)
        msg2 = Bool(); msg2.data = avoidance_trigger
        self.avoidance_trigger_pub.publish(msg2)
        msg3 = Bool(); msg3.data = return_to_path
        self.return_to_path_pub.publish(msg3)
        msg4 = Float32()
        msg4.data = -1.0 if obstacle_distance == float("inf") else obstacle_distance
        self.obstacle_distance_pub.publish(msg4)

    def state_text(self, value):
        return "ON" if value else "OFF"

    def print_log(self, obstacle_on_path, avoidance_trigger, return_to_path, nearest_distance, nearest_path_distance):
        d_text = "None" if nearest_distance      == float("inf") else f"{nearest_distance:.2f} m"
        p_text = "None" if nearest_path_distance == float("inf") else f"{nearest_path_distance:.2f} m"
        log_msg = (
            "\n========== Obstacle Decision ==========\n"
            f"obstacles             : {len(self.obstacles_map)}\n"
            f"obstacle_on_path      : {self.state_text(obstacle_on_path)}\n"
            f"avoidance_trigger     : {self.state_text(avoidance_trigger)}\n"
            f"return_to_path        : {self.state_text(return_to_path)}\n"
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
