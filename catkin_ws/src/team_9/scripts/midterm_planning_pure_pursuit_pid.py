#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from math import atan2, cos, pi, sin, sqrt

import numpy as np
import rospkg
import rospy
from morai_msgs.msg import CtrlCmd
from nav_msgs.msg import Odometry, Path
from std_msgs.msg import Int32, String
from tf.transformations import euler_from_quaternion


class PidController:
    def __init__(self, kp, ki, kd):
        self.kp = kp
        self.ki = ki
        self.kd = kd
        self.integral = 0.0
        self.prev_error = 0.0

    def control(self, target, current, dt):
        if dt <= 1e-3:
            dt = 1e-3
        error = target - current
        self.integral += error * dt
        derivative = (error - self.prev_error) / dt
        self.prev_error = error
        return self.kp * error + self.ki * self.integral + self.kd * derivative


class MidtermPlanningPurePursuitPid:
    def __init__(self):
        rospy.init_node("midterm_planning_pure_pursuit_pid")

        self.path_topic = rospy.get_param("~path_topic", "/planning_path")
        self.odom_topic = rospy.get_param("~odom_topic", "/odom")
        self.cmd_topic = rospy.get_param("~cmd_topic", "/ctrl_cmd_0")
        self.yolo_topic = rospy.get_param("~yolo_topic", "/yolo_detections")
        self.path_file = rospy.get_param("~path_file", "path.txt")
        self.planning_mode_topic = rospy.get_param(
            "~planning_mode_topic",
            "/midterm/planning_mode",
        )
        self.planning_mode = "GLOBAL"

        self.require_start_signal = rospy.get_param("~require_start_signal", True)
        self.start_signal_ids = self.read_int_list_param("~start_signal_ids", [3])
        self.longitudinal_mode = rospy.get_param("~longitudinal_mode", "velocity")
        if self.longitudinal_mode == "pid_accel":
            self.longitudinal_mode = "accel"

        if self.longitudinal_mode not in ["velocity", "accel"]:
            rospy.logwarn(
                "[midterm_pp_pid] unknown longitudinal_mode=%s, fallback to velocity",
                self.longitudinal_mode,
            )
            self.longitudinal_mode = "velocity"

        self.target_velocity = rospy.get_param("~target_velocity", 17.0)
        self.local_path_velocity = rospy.get_param("~local_path_velocity", 10.0)
        self.min_curve_velocity = rospy.get_param("~min_curve_velocity", 8.0)
        self.curve_slowdown = rospy.get_param("~curve_slowdown", True)
        self.slowdown_steer_deg_1 = rospy.get_param("~slowdown_steer_deg_1", 6.0)
        self.slowdown_steer_deg_2 = rospy.get_param("~slowdown_steer_deg_2", 12.0)
        self.slowdown_steer_deg_3 = rospy.get_param("~slowdown_steer_deg_3", 18.0)
        self.heading_curve_slowdown = rospy.get_param("~heading_curve_slowdown", True)
        self.heading_lookahead_distance = rospy.get_param(
            "~heading_lookahead_distance",
            14.0,
        )
        self.heading_slowdown_start_deg = rospy.get_param(
            "~heading_slowdown_start_deg",
            30.0,
        )
        self.heading_slowdown_full_deg = rospy.get_param(
            "~heading_slowdown_full_deg",
            120.0,
        )
        self.heading_curve_velocity = rospy.get_param("~heading_curve_velocity", 6.0)

        self.vehicle_length = rospy.get_param("~vehicle_length", 1.04)
        self.lfd_gain = rospy.get_param("~lfd_gain", 0.45)
        self.min_lfd = rospy.get_param("~min_lfd", 4.5)
        self.max_lfd = rospy.get_param("~max_lfd", 7.0)
        self.max_lfd_speed_kph = rospy.get_param("~max_lfd_speed_kph", 22.0)
        self.max_valid_speed_kph = rospy.get_param("~max_valid_speed_kph", 60.0)
        self.velocity_filter_alpha = rospy.get_param("~velocity_filter_alpha", 0.35)
        self.steering_gain = rospy.get_param("~steering_gain", 0.95)
        self.steering_filter_alpha = rospy.get_param("~steering_filter_alpha", 0.35)
        self.yaw_filter_alpha = rospy.get_param("~yaw_filter_alpha", 0.45)
        self.velocity_accel_limit_kph_s = rospy.get_param(
            "~velocity_accel_limit_kph_s",
            14.0,
        )
        self.velocity_decel_limit_kph_s = rospy.get_param(
            "~velocity_decel_limit_kph_s",
            30.0,
        )
        self.max_steer_deg = rospy.get_param("~max_steer_deg", 30.0)
        self.steering_rate_limit_deg = rospy.get_param("~steering_rate_limit_deg", 60.0)
        self.control_rate = rospy.get_param("~control_rate", 30.0)

        self.pid = PidController(
            rospy.get_param("~pid_kp", 0.35),
            rospy.get_param("~pid_ki", 0.0),
            rospy.get_param("~pid_kd", 0.03),
        )

        self.enable_finish_stop = rospy.get_param("~enable_finish_stop", True)
        self.finish_x = rospy.get_param("~finish_x", 125.42)
        self.finish_y = rospy.get_param("~finish_y", -85.0)
        self.finish_tolerance = rospy.get_param("~finish_tolerance", 0.35)
        self.finish_waypoint_margin = rospy.get_param("~finish_waypoint_margin", 8)
        self.finish_slowdown_waypoint_margin = rospy.get_param(
            "~finish_slowdown_waypoint_margin",
            40,
        )
        self.finish_slowdown_velocity = rospy.get_param(
            "~finish_slowdown_velocity",
            8.0,
        )
        self.relocalize_distance = rospy.get_param("~relocalize_distance", 8.0)
        self.global_path_min_ratio = rospy.get_param("~global_path_min_ratio", 0.8)
        self.enable_log = rospy.get_param("~enable_log", True)

        self.path = None
        self.has_path = False
        self.has_odom = False
        self.started = not self.require_start_signal
        self.finished = False

        self.ego_x = 0.0
        self.ego_y = 0.0
        self.ego_yaw = 0.0
        self.current_velocity_kph = 0.0
        self.current_cmd_velocity_kph = 0.0
        self.prev_odom_x = None
        self.prev_odom_y = None
        self.prev_odom_stamp = None
        self.velocity_initialized = False
        self.yaw_initialized = False
        self.current_steering = 0.0
        self.prev_waypoint = 0
        self.last_curve_sum_deg = 0.0
        self.last_curve_max_deg = 0.0
        self.global_points = self.load_global_path()

        self.cmd_pub = rospy.Publisher(self.cmd_topic, CtrlCmd, queue_size=1)
        rospy.Subscriber(self.path_topic, Path, self.path_callback, queue_size=1)
        rospy.Subscriber(self.odom_topic, Odometry, self.odom_callback, queue_size=1)
        rospy.Subscriber(self.yolo_topic, Int32, self.signal_callback, queue_size=10)
        rospy.Subscriber(self.planning_mode_topic, String, self.planning_mode_callback, queue_size=1)

        rospy.loginfo(
            "[midterm_pp_pid] path=%s odom=%s cmd=%s start_ids=%s",
            self.path_topic,
            self.odom_topic,
            self.cmd_topic,
            self.start_signal_ids,
        )
        self.main_loop()

    def read_int_list_param(self, name, default):
        value = rospy.get_param(name, default)
        if isinstance(value, str):
            return [int(item.strip()) for item in value.split(",") if item.strip()]
        return [int(item) for item in value]

    def load_global_path(self):
        rospack = rospkg.RosPack()
        pkg_path = rospack.get_path("team_9")
        full_path = self.path_file
        if not full_path.startswith("/"):
            full_path = pkg_path + "/path/" + self.path_file

        points = []
        with open(full_path, "r") as path_file:
            for line in path_file:
                tokens = line.split()
                if len(tokens) < 2:
                    continue
                points.append((float(tokens[0]), float(tokens[1])))
        return points

    def path_callback(self, msg):
        self.path = msg
        self.has_path = len(msg.poses) > 0

    def signal_callback(self, msg):
        if msg.data in self.start_signal_ids:
            if not self.started:
                rospy.loginfo("[midterm_pp_pid] YOLO start signal detected: %d", msg.data)
            self.started = True

    def planning_mode_callback(self, msg):
        mode = msg.data.strip().upper()
        if mode in ["GLOBAL", "LOCAL"]:
            self.planning_mode = mode

    def odom_callback(self, msg):
        self.ego_x = msg.pose.pose.position.x
        self.ego_y = msg.pose.pose.position.y
        if self.prev_odom_x is not None and self.prev_odom_y is not None:
            pose_jump = sqrt(
                (self.ego_x - self.prev_odom_x) ** 2
                + (self.ego_y - self.prev_odom_y) ** 2
            )
            if pose_jump > self.relocalize_distance:
                self.yaw_initialized = False
                self.velocity_initialized = False
                self.current_velocity_kph = 0.0
                self.current_cmd_velocity_kph = 0.0
                self.current_steering = 0.0

        q = msg.pose.pose.orientation
        _, _, measured_yaw = euler_from_quaternion([q.x, q.y, q.z, q.w])
        if not self.yaw_initialized:
            self.ego_yaw = measured_yaw
            self.yaw_initialized = True
        else:
            yaw_alpha = max(0.0, min(self.yaw_filter_alpha, 1.0))
            yaw_error = self.normalize_angle(measured_yaw - self.ego_yaw)
            self.ego_yaw = self.normalize_angle(self.ego_yaw + yaw_alpha * yaw_error)

        vx = msg.twist.twist.linear.x
        vy = msg.twist.twist.linear.y
        twist_speed = sqrt(vx * vx + vy * vy)

        stamp = msg.header.stamp if msg.header.stamp != rospy.Time(0) else rospy.Time.now()
        pose_delta_speed = None
        if self.prev_odom_stamp is not None:
            dt = (stamp - self.prev_odom_stamp).to_sec()
            if dt > 1e-3:
                dx = self.ego_x - self.prev_odom_x
                dy = self.ego_y - self.prev_odom_y
                pose_delta_speed = sqrt(dx * dx + dy * dy) / dt

        measured_velocity_kph = None
        if twist_speed > 0.05:
            measured_velocity_kph = twist_speed * 3.6
        elif pose_delta_speed is not None:
            measured_velocity_kph = pose_delta_speed * 3.6

        if measured_velocity_kph is not None:
            if measured_velocity_kph <= self.max_valid_speed_kph:
                if not self.velocity_initialized:
                    self.current_velocity_kph = measured_velocity_kph
                    self.velocity_initialized = True
                else:
                    alpha = max(0.0, min(self.velocity_filter_alpha, 1.0))
                    self.current_velocity_kph = (
                        alpha * measured_velocity_kph
                        + (1.0 - alpha) * self.current_velocity_kph
                    )
            else:
                rospy.logwarn_throttle(
                    1.0,
                    "[midterm_pp_pid] ignore velocity spike: %.1fkm/h",
                    measured_velocity_kph,
                )

        self.prev_odom_x = self.ego_x
        self.prev_odom_y = self.ego_y
        self.prev_odom_stamp = stamp
        self.has_odom = True

    def normalize_angle(self, angle):
        while angle > pi:
            angle -= 2.0 * pi
        while angle < -pi:
            angle += 2.0 * pi
        return angle

    def nearest_global_waypoint_in_range(self, start_idx, end_idx):
        best_idx = self.prev_waypoint
        best_dist = float("inf")
        for idx in range(start_idx, end_idx):
            px, py = self.global_points[idx]
            dist = (self.ego_x - px) ** 2 + (self.ego_y - py) ** 2
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        return best_idx, best_dist

    def find_global_waypoint(self):
        if not self.global_points:
            return 0

        start_idx = max(0, self.prev_waypoint - 30)
        end_idx = min(len(self.global_points), self.prev_waypoint + 140)
        if self.prev_waypoint <= 0:
            start_idx = 0
            end_idx = len(self.global_points)

        best_idx, best_dist = self.nearest_global_waypoint_in_range(start_idx, end_idx)

        if sqrt(best_dist) > self.relocalize_distance:
            best_idx, best_dist = self.nearest_global_waypoint_in_range(
                0,
                len(self.global_points),
            )
            self.current_steering = 0.0
            self.finished = False
            rospy.logwarn_throttle(
                1.0,
                "[midterm_pp_pid] relocalized wp=%d dist=%.2fm",
                best_idx,
                sqrt(best_dist),
            )

        self.prev_waypoint = best_idx
        return best_idx

    def finish_distance(self):
        if not self.global_points:
            return float("inf")

        finish_x, finish_y = self.global_points[-1]
        return sqrt((self.ego_x - finish_x) ** 2 + (self.ego_y - finish_y) ** 2)

    def should_finish_stop(self, current_waypoint):
        if not self.enable_finish_stop or not self.global_points:
            return False

        last_waypoint = len(self.global_points) - 1
        remaining = last_waypoint - current_waypoint

        # 도착 좌표를 따로 보지 않고 path.txt 마지막 index 기준으로 종료
        return (
            remaining <= self.finish_waypoint_margin
            and self.finish_distance() <= self.finish_tolerance
        )

    def make_stop_cmd(self):
        cmd = CtrlCmd()
        cmd.longlCmdType = 2 if self.longitudinal_mode == "velocity" else 1
        cmd.velocity = 0.0
        cmd.accel = 0.0
        cmd.brake = 1.0
        cmd.steering = 0.0
        return cmd

    def is_global_planning_path(self):
        if self.path is None or not self.global_points:
            return False
        min_global_size = max(200, int(len(self.global_points) * self.global_path_min_ratio))
        return len(self.path.poses) >= min_global_size

    def path_heading(self, idx):
        if not self.global_points:
            return 0.0
        idx = max(0, min(idx, len(self.global_points) - 2))
        px, py = self.global_points[idx]
        nx, ny = self.global_points[idx + 1]
        return atan2(ny - py, nx - px)

    def upcoming_heading_change(self, current_waypoint):
        if len(self.global_points) < 3:
            return 0.0, 0.0

        start_idx = max(0, min(current_waypoint, len(self.global_points) - 2))
        traveled = 0.0
        sum_change = 0.0
        max_change = 0.0
        prev_heading = self.path_heading(start_idx)

        for idx in range(start_idx + 1, len(self.global_points) - 1):
            px, py = self.global_points[idx - 1]
            cx, cy = self.global_points[idx]
            traveled += sqrt((cx - px) ** 2 + (cy - py) ** 2)
            if traveled > self.heading_lookahead_distance:
                break

            heading = self.path_heading(idx)
            delta = abs(self.normalize_angle(heading - prev_heading)) * 180.0 / pi
            sum_change += delta
            max_change = max(max_change, delta)
            prev_heading = heading

        return sum_change, max_change

    def target_velocity_for_heading(self, current_waypoint):
        if not self.heading_curve_slowdown:
            self.last_curve_sum_deg = 0.0
            self.last_curve_max_deg = 0.0
            return self.target_velocity

        curve_sum, curve_max = self.upcoming_heading_change(current_waypoint)
        self.last_curve_sum_deg = curve_sum
        self.last_curve_max_deg = curve_max

        if curve_sum <= self.heading_slowdown_start_deg:
            return self.target_velocity
        if curve_sum >= self.heading_slowdown_full_deg:
            return min(self.target_velocity, self.heading_curve_velocity)

        ratio = (
            (curve_sum - self.heading_slowdown_start_deg)
            / max(self.heading_slowdown_full_deg - self.heading_slowdown_start_deg, 1e-6)
        )
        ratio = max(0.0, min(ratio, 1.0))
        target = self.target_velocity + ratio * (
            self.heading_curve_velocity - self.target_velocity
        )
        return min(self.target_velocity, target)

    def find_pursuit_target(self, lfd, current_waypoint):
        is_global_path = self.is_global_planning_path()

        nearest_idx = 0
        nearest_dist = float("inf")
        if is_global_path:
            search_start = max(0, current_waypoint - 20)
            search_end = min(len(self.path.poses), current_waypoint + 140)
        else:
            search_start = 0
            search_end = len(self.path.poses)

        for idx in range(search_start, search_end):
            pose = self.path.poses[idx]
            px = pose.pose.position.x
            py = pose.pose.position.y
            dist = (px - self.ego_x) ** 2 + (py - self.ego_y) ** 2
            if dist < nearest_dist:
                nearest_dist = dist
                nearest_idx = idx

        fallback_idx = -1
        fallback_x = None
        fallback_y = None
        fallback_dist = -1.0
        prev_idx = -1
        prev_x = None
        prev_y = None
        prev_dist = None

        target_end = len(self.path.poses)
        if is_global_path:
            target_end = min(len(self.path.poses), nearest_idx + 160)

        for idx in range(nearest_idx, target_end):
            point = self.path.poses[idx].pose.position
            dx = point.x - self.ego_x
            dy = point.y - self.ego_y
            local_x = cos(self.ego_yaw) * dx + sin(self.ego_yaw) * dy
            local_y = -sin(self.ego_yaw) * dx + cos(self.ego_yaw) * dy

            if local_x <= 0.0:
                continue

            dist = sqrt(local_x * local_x + local_y * local_y)
            if dist > fallback_dist:
                fallback_idx = idx
                fallback_x = local_x
                fallback_y = local_y
                fallback_dist = dist
            if dist >= lfd:
                if (
                    prev_idx >= 0
                    and prev_dist is not None
                    and dist > prev_dist
                    and prev_dist < lfd
                ):
                    ratio = (lfd - prev_dist) / max(dist - prev_dist, 1e-6)
                    ratio = max(0.0, min(ratio, 1.0))
                    interp_x = prev_x + ratio * (local_x - prev_x)
                    interp_y = prev_y + ratio * (local_y - prev_y)
                    return nearest_idx, idx, interp_x, interp_y
                return nearest_idx, idx, local_x, local_y
            prev_idx = idx
            prev_x = local_x
            prev_y = local_y
            prev_dist = dist

        if fallback_idx >= 0:
            return nearest_idx, fallback_idx, fallback_x, fallback_y

        return nearest_idx, -1, None, None

    def target_velocity_for_steering(self, steering_rad, current_waypoint, path_mode):
        target = self.target_velocity
        if path_mode == "LOCAL":
            target = min(target, self.local_path_velocity)
            self.last_curve_sum_deg = 0.0
            self.last_curve_max_deg = 0.0
        else:
            target = min(target, self.target_velocity_for_heading(current_waypoint))

        if self.global_points:
            remaining = (len(self.global_points) - 1) - current_waypoint
            if remaining <= self.finish_slowdown_waypoint_margin:
                target = min(target, self.finish_slowdown_velocity)

        if not self.curve_slowdown:
            return target

        steer_deg = abs(steering_rad * 180.0 / pi)
        if steer_deg <= self.slowdown_steer_deg_1:
            return target
        if steer_deg >= self.slowdown_steer_deg_3:
            return min(target, self.min_curve_velocity)

        ratio = (
            (steer_deg - self.slowdown_steer_deg_1)
            / max(self.slowdown_steer_deg_3 - self.slowdown_steer_deg_1, 1e-6)
        )
        ratio = max(0.0, min(ratio, 1.0))
        curve_target = target + ratio * (self.min_curve_velocity - target)
        if steer_deg >= self.slowdown_steer_deg_2:
            curve_target = min(curve_target, max(self.min_curve_velocity, 13.0))
        return min(target, curve_target)

    def limit_velocity_command(self, target_velocity_kph):
        delta = target_velocity_kph - self.current_cmd_velocity_kph
        if delta >= 0.0:
            max_step = self.velocity_accel_limit_kph_s / max(self.control_rate, 1.0)
        else:
            max_step = self.velocity_decel_limit_kph_s / max(self.control_rate, 1.0)

        if abs(delta) <= max_step:
            self.current_cmd_velocity_kph = target_velocity_kph
        else:
            self.current_cmd_velocity_kph += max_step if delta > 0.0 else -max_step
        return self.current_cmd_velocity_kph

    def publish_drive_cmd(self, target_velocity_kph, steering_rad):
        cmd = CtrlCmd()
        cmd.steering = steering_rad

        if self.longitudinal_mode == "accel":
            cmd.longlCmdType = 1
            dt = 1.0 / max(self.control_rate, 1.0)
            accel_cmd = self.pid.control(
                target_velocity_kph,
                self.current_velocity_kph,
                dt,
            )
            cmd.velocity = 0.0
            if accel_cmd >= 0.0:
                cmd.accel = min(accel_cmd, 1.0)
                cmd.brake = 0.0
            else:
                cmd.accel = 0.0
                cmd.brake = min(abs(accel_cmd), 1.0)
        else:
            cmd.longlCmdType = 2
            cmd.velocity = target_velocity_kph
            cmd.accel = 0.0
            cmd.brake = 0.0

        self.cmd_pub.publish(cmd)

    def main_loop(self):
        rate = rospy.Rate(self.control_rate)

        while not rospy.is_shutdown():
            if not self.has_path or self.path is None or not self.has_odom:
                self.current_cmd_velocity_kph = 0.0
                self.cmd_pub.publish(self.make_stop_cmd())
                rospy.loginfo_throttle(
                    1.0,
                    "[midterm_pp_pid] waiting: path=%s odom=%s",
                    self.has_path,
                    self.has_odom,
                )
                rate.sleep()
                continue

            current_waypoint = self.find_global_waypoint()

            if self.finished or self.should_finish_stop(current_waypoint):
                self.finished = True
                self.current_cmd_velocity_kph = 0.0
                self.cmd_pub.publish(self.make_stop_cmd())
                rospy.loginfo_throttle(
                    1.0,
                    "[midterm_pp_pid] FINISH HOLD dist=%.3fm wp=%d/%d",
                    self.finish_distance(),
                    current_waypoint,
                    len(self.global_points) - 1,
                )
                rate.sleep()
                continue

            if not self.started:
                self.current_cmd_velocity_kph = 0.0
                self.cmd_pub.publish(self.make_stop_cmd())
                rospy.loginfo_throttle(
                    1.0,
                    "[midterm_pp_pid] red-light wait: waiting YOLO ids=%s",
                    self.start_signal_ids,
                )
                rate.sleep()
                continue

            lfd_speed = min(
                max(self.current_velocity_kph, 1.0),
                self.max_lfd_speed_kph,
            )
            lfd = self.lfd_gain * lfd_speed
            lfd = max(self.min_lfd, min(lfd, self.max_lfd))
            # path_mode = "GLOBAL" if self.is_global_planning_path() else "LOCAL"
            path_mode = self.planning_mode
            nearest_idx, target_idx, target_x, target_y = self.find_pursuit_target(
                lfd,
                current_waypoint,
            )

            if target_idx < 0:
                self.cmd_pub.publish(self.make_stop_cmd())
                rospy.logwarn_throttle(1.0, "[midterm_pp_pid] forward target not found")
                rate.sleep()
                continue

            alpha = atan2(target_y, target_x)
            target_steering = atan2(
                2.0 * self.vehicle_length * sin(alpha),
                lfd,
            )
            target_steering *= self.steering_gain

            max_steer = self.max_steer_deg * pi / 180.0
            target_steering = float(np.clip(target_steering, -max_steer, max_steer))
            steer_alpha = max(0.0, min(self.steering_filter_alpha, 1.0))
            target_steering = (
                steer_alpha * target_steering
                + (1.0 - steer_alpha) * self.current_steering
            )

            max_step = (self.steering_rate_limit_deg * pi / 180.0) / max(
                self.control_rate,
                1.0,
            )
            delta = target_steering - self.current_steering
            if abs(delta) <= max_step:
                self.current_steering = target_steering
            else:
                self.current_steering += max_step if delta > 0.0 else -max_step

            target_velocity = self.target_velocity_for_steering(
                self.current_steering,
                current_waypoint,
                path_mode,
            )
            target_velocity = self.limit_velocity_command(target_velocity)
            self.publish_drive_cmd(target_velocity, self.current_steering)

            if self.enable_log:
                rospy.loginfo_throttle(
                    0.5,
                    "[midterm_pp_pid] wp=%d/%d path_mode=%s path_near=%d target=%d "
                    "lfd=%.2f steer=%.1fdeg curve=%.1f/%.1fdeg target_v=%.1f current_v=%.1f",
                    current_waypoint,
                    len(self.global_points) - 1,
                    path_mode,
                    nearest_idx,
                    target_idx,
                    lfd,
                    self.current_steering * 180.0 / pi,
                    self.last_curve_sum_deg,
                    self.last_curve_max_deg,
                    target_velocity,
                    self.current_velocity_kph,
                )

            rate.sleep()


if __name__ == "__main__":
    try:
        MidtermPlanningPurePursuitPid()
    except rospy.ROSInterruptException:
        pass
