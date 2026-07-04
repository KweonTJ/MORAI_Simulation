#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import numpy as np
from math import sqrt, atan2, sin, cos, pi
from nav_msgs.msg import Path, Odometry
from morai_msgs.msg import CtrlCmd
from tf.transformations import euler_from_quaternion


class PurePursuit:
    def __init__(self):
        rospy.init_node("pure_pursuit", anonymous=True)

        # -----------------------------
        # Parameters
        # -----------------------------
        self.path_topic = rospy.get_param("~path_topic", "/planning_path")
        self.cmd_topic = rospy.get_param("~cmd_topic", "/ctrl_cmd")

        # ★ 절대 /Ego_topic 쓰지 않음
        self.status_topic = rospy.get_param("~status_topic", "/odom")

        self.wheel_base = rospy.get_param("~wheel_base", 2.7)
        self.k_lfd = rospy.get_param("~k_lfd", 1.0)
        self.min_lfd = rospy.get_param("~min_lfd", 3.0)
        self.max_lfd = rospy.get_param("~max_lfd", 30.0)
        self.target_v = rospy.get_param("~target_v", 20.0)   # km/h

        # ★ Lfd 계산 시 속도 상한
        # GPS 속도 노이즈가 있어도 look-ahead가 과도하게 커지지 않도록 제한
        self.max_lfd_speed_kph = rospy.get_param("~max_lfd_speed_kph", 25.0)
        self.max_lfd_speed_mps = self.max_lfd_speed_kph / 3.6

        # ★ steering rate limiter
        self.steering_rate_limit_deg = rospy.get_param("~steering_rate_limit_deg", 40.0)
        self.control_rate = rospy.get_param("~control_rate", 50.0)

        # -----------------------------
        # Variables
        # -----------------------------
        self.path = None
        self.is_path = False
        self.is_odom = False

        self.current_v = 0.0       # m/s
        self.current_v_kmh = 0.0   # km/h

        self.ego_x = 0.0
        self.ego_y = 0.0
        self.ego_yaw = 0.0

        self.current_steering = 0.0

        # -----------------------------
        # ROS I/O
        # -----------------------------
        rospy.Subscriber(self.path_topic, Path, self.path_callback, queue_size=1)
        rospy.Subscriber(self.status_topic, Odometry, self.odom_callback, queue_size=1)
        self.cmd_pub = rospy.Publisher(self.cmd_topic, CtrlCmd, queue_size=1)

        rospy.loginfo("[pure_pursuit] Started")
        rospy.loginfo("[pure_pursuit] path_topic: %s / status_topic: %s", self.path_topic, self.status_topic)

        self.main_loop()

    def path_callback(self, msg):
        self.path = msg
        self.is_path = True

    def odom_callback(self, msg):
        # /odom만 사용
        self.ego_x = msg.pose.pose.position.x
        self.ego_y = msg.pose.pose.position.y

        vx = msg.twist.twist.linear.x
        vy = msg.twist.twist.linear.y
        self.current_v = sqrt(vx * vx + vy * vy)
        self.current_v_kmh = self.current_v * 3.6

        odom_quaternion = (
            msg.pose.pose.orientation.x,
            msg.pose.pose.orientation.y,
            msg.pose.pose.orientation.z,
            msg.pose.pose.orientation.w
        )
        _, _, self.ego_yaw = euler_from_quaternion(odom_quaternion)

        self.is_odom = True

    def normalize_angle(self, angle):
        while angle > pi:
            angle -= 2.0 * pi
        while angle < -pi:
            angle += 2.0 * pi
        return angle

    def main_loop(self):
        rate = rospy.Rate(self.control_rate)

        while not rospy.is_shutdown():
            cmd = CtrlCmd()
            cmd.longlCmdType = 2
            cmd.accel = 0.0
            cmd.brake = 0.0

            if (not self.is_path or self.path is None or len(self.path.poses) == 0
                    or not self.is_odom):
                cmd.velocity = 0.0
                cmd.steering = 0.0
                self.cmd_pub.publish(cmd)

                rospy.loginfo_throttle(
                    1.0,
                    "[PurePursuit] 대기중... is_path=%s / is_odom=%s"
                    % (self.is_path, self.is_odom)
                )
                rate.sleep()
                continue

            # -----------------------------
            # 1. Lfd 계산
            # -----------------------------
            v_for_lfd = min(self.current_v, self.max_lfd_speed_mps)
            lfd = self.k_lfd * v_for_lfd
            lfd = max(self.min_lfd, min(lfd, self.max_lfd))

            # -----------------------------
            # 2. nearest point 찾기
            # -----------------------------
            nearest_idx = 0
            min_dist = float('inf')

            for i, pose in enumerate(self.path.poses):
                px = pose.pose.position.x
                py = pose.pose.position.y

                dx = px - self.ego_x
                dy = py - self.ego_y
                dist = sqrt(dx * dx + dy * dy)

                if dist < min_dist:
                    min_dist = dist
                    nearest_idx = i

            # -----------------------------
            # 3. nearest 이후에서 전방 look-ahead point 찾기
            # -----------------------------
            target_idx = -1
            target_local_x = None
            target_local_y = None
            target_global_x = None
            target_global_y = None

            for i in range(nearest_idx, len(self.path.poses)):
                pose = self.path.poses[i].pose.position
                dx = pose.x - self.ego_x
                dy = pose.y - self.ego_y

                # Global -> Local
                local_x = cos(self.ego_yaw) * dx + sin(self.ego_yaw) * dy
                local_y = -sin(self.ego_yaw) * dx + cos(self.ego_yaw) * dy

                # ★ 전방점만 사용
                if local_x <= 0.0:
                    continue

                dist = sqrt(local_x * local_x + local_y * local_y)

                if dist >= lfd:
                    target_idx = i
                    target_local_x = local_x
                    target_local_y = local_y
                    target_global_x = pose.x
                    target_global_y = pose.y
                    break

            # -----------------------------
            # 4. forward point 없으면 fallback
            # -----------------------------
            if target_idx == -1:
                # 전방점이 하나도 없으면 가장 마지막 점을 보되,
                # 그것도 뒤쪽이면 정지하는 게 안전함
                last_pose = self.path.poses[-1].pose.position
                dx = last_pose.x - self.ego_x
                dy = last_pose.y - self.ego_y

                local_x = cos(self.ego_yaw) * dx + sin(self.ego_yaw) * dy
                local_y = -sin(self.ego_yaw) * dx + cos(self.ego_yaw) * dy

                if local_x <= 0.0:
                    cmd.velocity = 0.0
                    cmd.steering = 0.0
                    self.current_steering = 0.0
                    self.cmd_pub.publish(cmd)

                    rospy.logwarn_throttle(
                        1.0,
                        "[PurePursuit] forward point not found -> stop"
                    )
                    rate.sleep()
                    continue

                target_idx = len(self.path.poses) - 1
                target_local_x = local_x
                target_local_y = local_y
                target_global_x = last_pose.x
                target_global_y = last_pose.y

            # -----------------------------
            # 5. path heading 계산 (디버그용)
            # -----------------------------
            if target_idx < len(self.path.poses) - 1:
                p1 = self.path.poses[target_idx].pose.position
                p2 = self.path.poses[target_idx + 1].pose.position
                path_heading = atan2(p2.y - p1.y, p2.x - p1.x)
            else:
                if target_idx > 0:
                    p0 = self.path.poses[target_idx - 1].pose.position
                    p1 = self.path.poses[target_idx].pose.position
                    path_heading = atan2(p1.y - p0.y, p1.x - p0.x)
                else:
                    path_heading = self.ego_yaw

            heading_error = self.normalize_angle(path_heading - self.ego_yaw)

            # -----------------------------
            # 6. steering 계산
            # -----------------------------
            alpha = atan2(target_local_y, target_local_x)
            target_steering = atan2(
                2.0 * self.wheel_base * sin(alpha),
                lfd
            )

            max_steer = 30.0 * pi / 180.0
            target_steering = np.clip(target_steering, -max_steer, max_steer)

            # -----------------------------
            # 7. steering rate limiter
            # -----------------------------
            max_step = (self.steering_rate_limit_deg * pi / 180.0) / self.control_rate
            delta = target_steering - self.current_steering

            if abs(delta) <= max_step:
                self.current_steering = target_steering
            else:
                self.current_steering += max_step if delta > 0 else -max_step

            # -----------------------------
            # 8. publish
            # -----------------------------
            cmd.velocity = self.target_v
            cmd.steering = self.current_steering
            self.cmd_pub.publish(cmd)

            # -----------------------------
            # 9. debug log
            # -----------------------------
            rospy.loginfo_throttle(
                1.0,
                "[PurePursuit] V: %.1f km/h | Lfd: %.2f m | nearest: %d | target: %d | "
                "local_x: %.2f | local_y: %.2f | yaw: %.1f deg | hdg_err: %.1f deg | "
                "Target: %.1f deg | Applied: %.1f deg"
                % (
                    self.current_v_kmh,
                    lfd,
                    nearest_idx,
                    target_idx,
                    target_local_x,
                    target_local_y,
                    self.ego_yaw * 180.0 / pi,
                    heading_error * 180.0 / pi,
                    target_steering * 180.0 / pi,
                    self.current_steering * 180.0 / pi
                )
            )

            rate.sleep()


if __name__ == "__main__":
    try:
        PurePursuit()
    except rospy.ROSInterruptException:
        pass

