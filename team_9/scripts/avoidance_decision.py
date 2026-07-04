#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import tf
import numpy as np

from math import sqrt
from std_msgs.msg import Bool, Float32
from geometry_msgs.msg import PointStamped
from nav_msgs.msg import Path, Odometry


class ObstacleDecisionNode:
    def __init__(self):
        rospy.init_node("avoidance_decision")  # ★ anonymous=True 제거 (launch private param 매칭 위해)

        self.obstacle_topic = rospy.get_param(
            "~obstacle_topic",
            "/confirmed_obstacle_positions"
        )
        self.local_path_topic = rospy.get_param(
            "~local_path_topic",
            "/local_path"
        )
        self.odom_topic = rospy.get_param(
            "~odom_topic",
            "/odom"
        )

        self.path_check_width = rospy.get_param(
            "~path_check_width",
            1.0
        )

        self.avoidance_start_distance = rospy.get_param(
            "~avoidance_start_distance",
            12.0
        )

        self.return_clear_distance = rospy.get_param(
            "~return_clear_distance",
            15.0
        )

        self.obstacle_timeout = rospy.get_param(
            "~obstacle_timeout",
            0.5
        )

        self.decision_rate = rospy.get_param(
            "~decision_rate",
            20.0
        )

        self.target_frame = rospy.get_param(
            "~target_frame",
            "map"
        )

        self.enable_log = rospy.get_param(
            "~enable_log",
            True
        )

        # ★ 후방 판정 각도 마진 (deg). 정후방(180도) 기준 ±margin 만큼 여유를 둬서
        #    측면 장애물이 부호/각도 흔들림으로 순간적으로 사라진 것처럼 오판되는 걸 방지
        self.behind_angle_margin_deg = rospy.get_param(
            "~behind_angle_margin_deg",
            10.0
        )

        self.local_path = None
        self.is_path = False

        self.ego_x = 0.0
        self.ego_y = 0.0
        self.ego_yaw = 0.0
        self.is_odom = False

        self.obstacles_map = []
        self.is_avoiding = False
        self.nearest_obstacle_distance = float("inf")

        self.tf_listener = tf.TransformListener()

        rospy.Subscriber(
            self.obstacle_topic,
            PointStamped,
            self.obstacle_callback,
            queue_size=10
        )

        rospy.Subscriber(
            self.local_path_topic,
            Path,
            self.local_path_callback,
            queue_size=1
        )

        rospy.Subscriber(
            self.odom_topic,
            Odometry,
            self.odom_callback,
            queue_size=1
        )

        self.obstacle_on_path_pub = rospy.Publisher(
            "/obstacle_on_path",
            Bool,
            queue_size=1
        )

        self.avoidance_trigger_pub = rospy.Publisher(
            "/avoidance_trigger",
            Bool,
            queue_size=1
        )

        self.return_to_path_pub = rospy.Publisher(
            "/return_to_path",
            Bool,
            queue_size=1
        )

        self.obstacle_distance_pub = rospy.Publisher(
            "/obstacle_distance",
            Float32,
            queue_size=1
        )

        self.obstacle_position_map_pub = rospy.Publisher(
            "/obstacle_position_map",
            PointStamped,
            queue_size=10
        )

        rospy.loginfo("[avoidance_decision] Started and Matched with Lidar Node")
        self.main_loop()

    def obstacle_callback(self, msg):
        try:
            obs_lidar = PointStamped()
            obs_lidar.header.frame_id = msg.header.frame_id
            obs_lidar.header.stamp = rospy.Time(0)
            obs_lidar.point.x = msg.point.x
            obs_lidar.point.y = msg.point.y
            obs_lidar.point.z = msg.point.z

            self.tf_listener.waitForTransform(
                self.target_frame,
                obs_lidar.header.frame_id,
                rospy.Time(0),
                rospy.Duration(0.1)
            )

            obs_map = self.tf_listener.transformPoint(
                self.target_frame,
                obs_lidar
            )
            obs_map.header.stamp = rospy.Time.now()

            self.obstacles_map.append({
                "point": obs_map,
                "stamp": rospy.Time.now()
            })

            self.obstacle_position_map_pub.publish(obs_map)

        except (tf.LookupException, tf.ConnectivityException, tf.ExtrapolationException) as e:
            rospy.logwarn_throttle(1.0, "[avoidance_decision] TF 변환 실패: %s", str(e))

    def local_path_callback(self, msg):
        self.local_path = msg
        self.is_path = True

    def odom_callback(self, msg):
        self.ego_x = msg.pose.pose.position.x
        self.ego_y = msg.pose.pose.position.y

        q = msg.pose.pose.orientation
        _, _, self.ego_yaw = tf.transformations.euler_from_quaternion(
            [q.x, q.y, q.z, q.w]
        )

        self.is_odom = True

    def remove_old_obstacles(self):
        now = rospy.Time.now()
        valid_obstacles = []
        for obs in self.obstacles_map:
            age = (now - obs["stamp"]).to_sec()
            if age <= self.obstacle_timeout:
                valid_obstacles.append(obs)
        self.obstacles_map = valid_obstacles

    def calc_distance_from_ego(self, obs_point):
        dx = obs_point.x - self.ego_x
        dy = obs_point.y - self.ego_y
        return sqrt(dx * dx + dy * dy)

    def is_behind_ego(self, obs_point):
        # ★ 각도 기반 판정: 정후방(180도) 기준 ±margin_deg 안쪽만 "후방"으로 인정
        #    거리(m) 기반 dot < -threshold 방식은 가까운/먼 장애물에서 일관성이 떨어져서
        #    코사인(각도) 기준으로 통일함
        dx = obs_point.x - self.ego_x
        dy = obs_point.y - self.ego_y
        dist = sqrt(dx * dx + dy * dy)

        if dist < 1e-3:
            return False

        heading_x = np.cos(self.ego_yaw)
        heading_y = np.sin(self.ego_yaw)

        dot = dx * heading_x + dy * heading_y
        cos_angle = dot / dist  # 헤딩 벡터와 장애물 방향 사이 각도의 코사인

        margin_cos = -np.cos(np.radians(self.behind_angle_margin_deg))
        return cos_angle < margin_cos

    def calc_min_distance_to_path(self, obs_point, max_check_distance):
        if self.local_path is None or len(self.local_path.poses) == 0:
            return float("inf")

        min_dist = float("inf")
        for pose in self.local_path.poses:
            path_x = pose.pose.position.x
            path_y = pose.pose.position.y

            path_dist_from_ego = sqrt(
                (path_x - self.ego_x) ** 2 +
                (path_y - self.ego_y) ** 2
            )

            if path_dist_from_ego > max_check_distance:
                continue

            dx = path_x - obs_point.x
            dy = path_y - obs_point.y
            dist = sqrt(dx * dx + dy * dy)

            if dist < min_dist:
                min_dist = dist

        return min_dist

    def decide(self):
        self.remove_old_obstacles()

        obstacle_on_path = False
        avoidance_trigger = False
        return_to_path = False

        nearest_distance = float("inf")
        nearest_path_distance = float("inf")

        if not self.is_path or not self.is_odom:
            self.publish_result(False, False, False, float("inf"))

            if self.enable_log:
                self.print_log(False, False, False, float("inf"), float("inf"))

            return

        for obs in self.obstacles_map:
            obs_point = obs["point"].point

            if self.is_behind_ego(obs_point):
                continue  # ★ 후방 장애물 제외 (각도 마진 적용)

            distance_from_ego = self.calc_distance_from_ego(obs_point)

            max_check_distance = max(
                self.avoidance_start_distance,
                self.return_clear_distance
            )

            if distance_from_ego > max_check_distance:
                continue

            min_path_dist = self.calc_min_distance_to_path(
                obs_point,
                max_check_distance
            )

            if distance_from_ego < nearest_distance:
                nearest_distance = distance_from_ego
                nearest_path_distance = min_path_dist

            if min_path_dist <= self.path_check_width:
                obstacle_on_path = True

                if distance_from_ego <= self.avoidance_start_distance:
                    avoidance_trigger = True

        if avoidance_trigger:
            self.is_avoiding = True

        if self.is_avoiding:
            path_blocked_for_return = False

            for obs in self.obstacles_map:
                obs_point = obs["point"].point

                if self.is_behind_ego(obs_point):
                    continue  # ★ 후방 장애물 제외 (각도 마진 적용)

                distance_from_ego = self.calc_distance_from_ego(obs_point)

                if distance_from_ego > self.return_clear_distance:
                    continue

                min_path_dist = self.calc_min_distance_to_path(
                    obs_point,
                    self.return_clear_distance
                )

                if min_path_dist <= self.path_check_width:
                    path_blocked_for_return = True
                    break

            if not path_blocked_for_return:
                return_to_path = True
                self.is_avoiding = False
            else:
                return_to_path = False

        self.nearest_obstacle_distance = nearest_distance

        self.publish_result(
            obstacle_on_path,
            avoidance_trigger,
            return_to_path,
            nearest_distance
        )

        if self.enable_log:
            self.print_log(
                obstacle_on_path,
                avoidance_trigger,
                return_to_path,
                nearest_distance,
                nearest_path_distance
            )

    def publish_result(self, obstacle_on_path, avoidance_trigger, return_to_path, obstacle_distance):
        msg1 = Bool()
        msg1.data = obstacle_on_path
        self.obstacle_on_path_pub.publish(msg1)

        msg2 = Bool()
        msg2.data = avoidance_trigger
        self.avoidance_trigger_pub.publish(msg2)

        msg3 = Bool()
        msg3.data = return_to_path
        self.return_to_path_pub.publish(msg3)

        msg4 = Float32()
        msg4.data = -1.0 if obstacle_distance == float("inf") else obstacle_distance
        self.obstacle_distance_pub.publish(msg4)

    def state_text(self, value):
        return "ON" if value else "OFF"

    def print_log(self, obstacle_on_path, avoidance_trigger, return_to_path, nearest_distance, nearest_path_distance):
        d_text = "None" if nearest_distance == float("inf") else f"{nearest_distance:.2f} m"
        p_text = "None" if nearest_path_distance == float("inf") else f"{nearest_path_distance:.2f} m"

        log_msg = (
            "\n========== Obstacle Decision ==========\n"
            f"obstacles             : {len(self.obstacles_map)}\n"
            f"obstacle_on_path      : {self.state_text(obstacle_on_path)}\n"
            f"avoidance_trigger     : {self.state_text(avoidance_trigger)}\n"
            f"return_to_path        : {self.state_text(return_to_path)}\n"
            f"is_avoiding_state     : {self.state_text(self.is_avoiding)}\n"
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
