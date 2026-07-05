#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import rospkg
from math import cos, sin, sqrt, pow, atan2, pi
from geometry_msgs.msg import Point, PoseStamped
from nav_msgs.msg import Odometry, Path
from morai_msgs.msg import CtrlCmd
from std_msgs.msg import Int32

import numpy as np
from tf.transformations import euler_from_quaternion

class pure_pursuit:
    def __init__(self):
        rospy.init_node('pure_pursuit', anonymous=True)

        self.odom_topic = rospy.get_param("~odom_topic", "/odom")
        self.cmd_topic = rospy.get_param("~cmd_topic", "/ctrl_cmd_0")
        self.yolo_topic = rospy.get_param("~yolo_topic", "/yolo_detections")
        self.path_file = rospy.get_param("~path_file", "path.txt")
        self.longitudinal_mode = rospy.get_param("~longitudinal_mode", "velocity").lower()
        if self.longitudinal_mode not in ["velocity", "pid_accel"]:
            rospy.logwarn(
                "[pure_pursuit_pid] unknown longitudinal_mode=%s, fallback to velocity",
                self.longitudinal_mode
            )
            self.longitudinal_mode = "velocity"

        self.control_rate = rospy.get_param("~control_rate", 30.0)
        self.vehicle_length = rospy.get_param("~vehicle_length", 1.04)
        self.lfd = 8.0
        self.min_lfd = rospy.get_param("~min_lfd", 3.0)
        self.max_lfd = rospy.get_param("~max_lfd", 12.0)
        self.lfd_gain = rospy.get_param("~lfd_gain", 0.30)
        self.steering_gain = rospy.get_param("~steering_gain", 1.25)
        self.target_velocity = rospy.get_param("~target_velocity", 19.5)
        self.max_steer_deg = rospy.get_param("~max_steer_deg", 30.0)
        self.steering_rate_limit_deg = rospy.get_param("~steering_rate_limit_deg", 40.0)

        self.start_signal_id = rospy.get_param("~start_signal_id", 3)
        self.use_traffic_light_start = rospy.get_param("~use_traffic_light_start", True)
        self.is_started = not self.use_traffic_light_start

        self.enable_path_finish_stop = rospy.get_param("~enable_path_finish_stop", True)
        self.finish_waypoint_margin = rospy.get_param("~finish_waypoint_margin", 0)
        self.is_finished = False

        # MORAI에서 차량을 path 시작점으로 다시 옮겼을 때 내부 상태 초기화
        self.auto_reset_on_start_pose = rospy.get_param("~auto_reset_on_start_pose", True)
        self.start_pose_reset_dist = rospy.get_param("~start_pose_reset_dist", 2.0)
        self.start_pose_reset_wp_threshold = rospy.get_param("~start_pose_reset_wp_threshold", 50)
        self._last_reset_time = rospy.Time(0)
        self._reset_cooldown = rospy.Duration(2.0)

        rospy.Subscriber(self.odom_topic, Odometry, self.odom_callback)
        rospy.Subscriber(self.yolo_topic, Int32, self.traffic_light_callback)
        self.ctrl_cmd_pub = rospy.Publisher(self.cmd_topic, CtrlCmd, queue_size=1)

        self.ctrl_cmd_msg = CtrlCmd()
        self.ctrl_cmd_msg.longlCmdType = 2

        self.is_odom = False 
        self.is_path = False
        self.is_look_forward_point = False

        self.forward_point = Point()
        self.current_postion = Point()
        self.twist_velocity_kph = 0.0
        self.pose_velocity_kph = 0.0
        self.current_velocity_kph = 0.0
        self.current_velocity_source = "odom_pose_delta"
        self.current_steering = 0.0
        self.current_waypoint = -1
        self.forward_waypoint = -1
        self.vehicle_yaw = 0.0
        self.prev_odom_time = None
        self.prev_odom_x = None
        self.prev_odom_y = None

        self.pid = pidControl()
        self.pid.controlTime = 1.0 / self.control_rate
        self.pid.p_gain = rospy.get_param("~p_gain", self.pid.p_gain)
        self.pid.i_gain = rospy.get_param("~i_gain", self.pid.i_gain)
        self.pid.d_gain = rospy.get_param("~d_gain", self.pid.d_gain)

        self.global_path = Path()
        self.global_path.header.frame_id = "map"
        self.velocity_list = []

        rospack = rospkg.RosPack()
        pkg_path = rospack.get_path('team_9')
        full_path = pkg_path + '/path/' + self.path_file
        self.load_global_path(full_path)

        if self.is_path:
            self.vel_planning = velocityPlanning(self.target_velocity / 3.6, 0.15)
            self.velocity_list = self.vel_planning.curvedBaseVelocity(self.global_path, 50)
            rospy.loginfo(
                "[pure_pursuit_pid] velocity planning ready: %d points, target %.1fkm/h",
                len(self.velocity_list),
                self.target_velocity
            )

        rospy.loginfo(
            "[pure_pursuit_pid] odom=%s cmd=%s yolo=%s start_gate=%s longitudinal_mode=%s",
            self.odom_topic,
            self.cmd_topic,
            self.yolo_topic,
            self.use_traffic_light_start,
            self.longitudinal_mode
        )

        self.main_loop()

    def load_global_path(self, full_path):
        try:
            with open(full_path, 'r') as f:
                for line_no, line in enumerate(f, start=1):
                    tmp = line.split()
                    if not tmp or tmp[0].startswith("#"):
                        continue
                    if len(tmp) < 2:
                        rospy.logwarn(
                            "[pure_pursuit_pid] skip invalid path line %d: %s",
                            line_no,
                            line.strip()
                        )
                        continue

                    pose = PoseStamped()
                    pose.pose.position.x = float(tmp[0])
                    pose.pose.position.y = float(tmp[1])
                    pose.pose.position.z = float(tmp[2]) if len(tmp) >= 3 else 0.0
                    pose.pose.orientation.w = 1.0
                    self.global_path.poses.append(pose)

            self.is_path = len(self.global_path.poses) > 0
            if self.is_path:
                rospy.loginfo(
                    "[pure_pursuit_pid] loaded global path: %s (%d poses)",
                    full_path,
                    len(self.global_path.poses)
                )
            else:
                rospy.logerr("[pure_pursuit_pid] global path is empty: %s", full_path)

        except Exception as e:
            self.is_path = False
            rospy.logerr("[pure_pursuit_pid] failed to load global path: %s (%s)", full_path, e)

    def main_loop(self):
        rate = rospy.Rate(self.control_rate)
        while not rospy.is_shutdown():
            if not self.is_path or len(self.global_path.poses) == 0 or not self.is_odom:
                self.pid.reset()
                self.publish_stop()
                rospy.loginfo_throttle(
                    1.0,
                    "[pure_pursuit_pid] waiting... is_path=%s is_odom=%s",
                    self.is_path,
                    self.is_odom
                )
                rate.sleep()
                continue

            if not self.is_started:
                self.pid.reset()
                self.publish_stop()
                rospy.loginfo_throttle(
                    1.0,
                    "[pure_pursuit_pid] waiting for YOLO start signal id=%s",
                    self.start_signal_id
                )
                rate.sleep()
                continue

            self.check_auto_reset_on_start_pose()

            if not self.is_started:
                rate.sleep()
                continue

            self.current_waypoint = self.get_current_waypoint(self.global_path)

            self.current_waypoint = self.get_current_waypoint(self.global_path)
            if self.current_waypoint < 0:
                self.pid.reset()
                self.publish_stop()
                rospy.logwarn_throttle(1.0, "[pure_pursuit_pid] current waypoint not found")
                rate.sleep()
                continue

            if self.enable_path_finish_stop and self.is_path_finished():
                self.is_finished = True

            if self.is_finished:
                self.pid.reset()
                self.publish_stop()
                rospy.loginfo_throttle(
                    1.0,
                    "[pure_pursuit_pid] path finish reached: wp=%d/%d",
                    self.current_waypoint,
                    len(self.global_path.poses) - 1
                )
                rate.sleep()
                continue

            target_steering = self.calc_pure_pursuit()
            if not self.is_look_forward_point:
                self.pid.reset()
                self.publish_stop()
                rospy.logwarn_throttle(1.0, "[pure_pursuit_pid] forward point not found")
                rate.sleep()
                continue

            self.current_steering = self.apply_steering_rate_limit(target_steering)

            target_velocity_kph = self.get_target_velocity_kph()
            self.publish_drive_cmd(target_velocity_kph)

            rospy.loginfo_throttle(
                0.5,
                "[pure_pursuit_pid] wp=%d target_wp=%d lfd=%.2f target=%.1fkm/h current=%.1fkm/h(%s) steering=%.3f mode=%s velocity=%.1f accel=%.2f brake=%.2f",
                self.current_waypoint,
                self.forward_waypoint,
                self.lfd,
                target_velocity_kph,
                self.current_velocity_kph,
                self.speed_source(),
                self.current_steering,
                self.longitudinal_mode,
                self.ctrl_cmd_msg.velocity,
                self.ctrl_cmd_msg.accel,
                self.ctrl_cmd_msg.brake
            )

            rate.sleep()

    def publish_stop(self):
        self.current_steering = 0.0
        self.ctrl_cmd_msg.longlCmdType = 2 if self.longitudinal_mode == "velocity" else 1
        self.ctrl_cmd_msg.velocity = 0.0
        self.ctrl_cmd_msg.steering = 0.0
        self.ctrl_cmd_msg.accel = 0.0
        self.ctrl_cmd_msg.brake = 1.0
        self.ctrl_cmd_pub.publish(self.ctrl_cmd_msg)

    def reset_drive_state(self, wait_for_start_signal=True):
        self.pid.reset()

        self.is_finished = False
        self.is_look_forward_point = False

        self.current_steering = 0.0
        self.current_waypoint = -1
        self.forward_waypoint = -1

        self.prev_waypoint = -1

        self.prev_odom_time = None
        self.prev_odom_x = None
        self.prev_odom_y = None

        self.twist_velocity_kph = 0.0
        self.pose_velocity_kph = 0.0
        self.current_velocity_kph = 0.0
        self.current_velocity_source = "reset"

        if wait_for_start_signal and self.use_traffic_light_start:
            self.is_started = False
        else:
            self.is_started = True

        self.publish_stop()

    def publish_drive_cmd(self, target_velocity_kph):
        self.ctrl_cmd_msg.steering = self.current_steering

        if target_velocity_kph <= 0.1:
            self.pid.reset()
            self.ctrl_cmd_msg.longlCmdType = 2 if self.longitudinal_mode == "velocity" else 1
            self.ctrl_cmd_msg.velocity = 0.0
            self.ctrl_cmd_msg.accel = 0.0
            self.ctrl_cmd_msg.brake = 1.0
            self.ctrl_cmd_pub.publish(self.ctrl_cmd_msg)
            return

        if self.longitudinal_mode == "pid_accel":
            accel_cmd = self.pid.pid(target_velocity_kph, self.current_velocity_kph)
            self.ctrl_cmd_msg.longlCmdType = 1
            self.ctrl_cmd_msg.velocity = 0.0
            if accel_cmd >= 0.0:
                self.ctrl_cmd_msg.accel = min(accel_cmd, 1.0)
                self.ctrl_cmd_msg.brake = 0.0
            else:
                self.ctrl_cmd_msg.accel = 0.0
                self.ctrl_cmd_msg.brake = min(abs(accel_cmd), 1.0)
        else:
            self.pid.reset()
            self.ctrl_cmd_msg.longlCmdType = 2
            self.ctrl_cmd_msg.velocity = target_velocity_kph
            self.ctrl_cmd_msg.accel = 0.0
            self.ctrl_cmd_msg.brake = 0.0

        self.ctrl_cmd_pub.publish(self.ctrl_cmd_msg)

    def is_path_finished(self):
        if len(self.global_path.poses) == 0 or self.current_waypoint < 0:
            return False

        last_waypoint = len(self.global_path.poses) - 1
        return last_waypoint - self.current_waypoint <= self.finish_waypoint_margin

    def check_auto_reset_on_start_pose(self):
        if not self.auto_reset_on_start_pose:
            return

        if not self.is_path or len(self.global_path.poses) == 0:
            return

        now = rospy.Time.now()
        if now - self._last_reset_time < self._reset_cooldown:
            return

        start_pose = self.global_path.poses[0].pose.position
        dx = self.current_postion.x - start_pose.x
        dy = self.current_postion.y - start_pose.y
        dist_to_start = sqrt(dx * dx + dy * dy)

        # 이미 시작부 근처를 정상 주행 중이면 리셋하지 않음
        if 0 <= self.current_waypoint <= self.start_pose_reset_wp_threshold:
            return

        # 차량이 path 시작점 근처로 순간 이동한 경우 내부 상태 리셋
        if dist_to_start <= self.start_pose_reset_dist:
            rospy.logwarn(
                "[pure_pursuit_pid] start pose detected again. reset internal drive state. dist=%.2f prev_wp=%s",
                dist_to_start,
                getattr(self, 'prev_waypoint', -1)
            )
            self._last_reset_time = now
            self.reset_drive_state(wait_for_start_signal=True)

    def get_target_velocity_kph(self):
        target_velocity_kph = self.target_velocity
        if 0 <= self.current_waypoint < len(self.velocity_list):
            target_velocity_kph = min(
                target_velocity_kph,
                self.velocity_list[self.current_waypoint] * 3.6
            )
        return max(0.0, target_velocity_kph)

    def apply_steering_rate_limit(self, target_steering):
        max_step = (self.steering_rate_limit_deg * pi / 180.0) / self.control_rate
        delta = target_steering - self.current_steering
        if abs(delta) <= max_step:
            return target_steering
        return self.current_steering + (max_step if delta > 0.0 else -max_step)

    # 🚥 YOLO 콜백 함수
    def traffic_light_callback(self, msg):
        if self.is_started:
            return
        if msg.data == self.start_signal_id:
            rospy.loginfo("[YOLO] start signal detected: id=%s", msg.data)
            self.is_started = True

    # 📍 Odom 콜백 함수
    def odom_callback(self, msg):
        self.is_odom = True
        current_x = msg.pose.pose.position.x
        current_y = msg.pose.pose.position.y

        current_time = msg.header.stamp
        if current_time.to_sec() <= 0.0:
            current_time = rospy.Time.now()

        if self.prev_odom_time is not None:
            dt = (current_time - self.prev_odom_time).to_sec()
            if dt > 0.001:
                dx = current_x - self.prev_odom_x
                dy = current_y - self.prev_odom_y
                self.pose_velocity_kph = sqrt(dx * dx + dy * dy) / dt * 3.6
                if self.pose_velocity_kph < 0.05:
                    self.pose_velocity_kph = 0.0

        self.prev_odom_time = current_time
        self.prev_odom_x = current_x
        self.prev_odom_y = current_y

        self.current_postion.x = current_x
        self.current_postion.y = current_y
        
        odom_quaternion = (msg.pose.pose.orientation.x, msg.pose.pose.orientation.y, msg.pose.pose.orientation.z, msg.pose.pose.orientation.w)
        _, _, self.vehicle_yaw = euler_from_quaternion(odom_quaternion)
        
        vx = msg.twist.twist.linear.x
        vy = msg.twist.twist.linear.y
        self.twist_velocity_kph = sqrt(vx**2 + vy**2) * 3.6
        if self.twist_velocity_kph > 0.05:
            self.current_velocity_kph = self.twist_velocity_kph
            self.current_velocity_source = "odom_twist"
        else:
            self.current_velocity_kph = self.pose_velocity_kph
            self.current_velocity_source = "odom_pose_delta"

    def speed_source(self):
        return self.current_velocity_source

    def get_current_waypoint(self, global_path):
        min_dist = float('inf')        
        current_waypoint = -1

        if len(global_path.poses) == 0:
            return current_waypoint

        if hasattr(self, 'prev_waypoint') and self.prev_waypoint >= 0:
            start_idx = max(0, self.prev_waypoint - 20)
            end_idx = min(len(global_path.poses), self.prev_waypoint + 80)
        else:
            start_idx = 0
            end_idx = len(global_path.poses)

        for i in range(start_idx, end_idx):
            dx = self.current_postion.x - global_path.poses[i].pose.position.x
            dy = self.current_postion.y - global_path.poses[i].pose.position.y
            dist = sqrt(pow(dx, 2) + pow(dy, 2))
            if min_dist > dist:
                min_dist = dist
                current_waypoint = i
                
        self.prev_waypoint = current_waypoint
        return current_waypoint

    def calc_pure_pursuit(self):
        virtual_vel = max(self.current_velocity_kph, 10.0) 
        self.lfd = self.lfd_gain * virtual_vel
    
        self.lfd = max(self.min_lfd, min(self.max_lfd, self.lfd))

        vehicle_position = self.current_postion
        self.is_look_forward_point = False
        self.forward_waypoint = -1

        translation = [vehicle_position.x, vehicle_position.y]

        trans_matrix = np.array([
                [cos(self.vehicle_yaw), -sin(self.vehicle_yaw), translation[0]],
                [sin(self.vehicle_yaw), cos(self.vehicle_yaw), translation[1]],
                [0                    , 0                    , 1             ]])

        det_trans_matrix = np.linalg.inv(trans_matrix)

        start_idx = self.current_waypoint if hasattr(self, 'current_waypoint') and self.current_waypoint != -1 else 0

        for i in range(start_idx, len(self.global_path.poses)):
            path_point = self.global_path.poses[i].pose.position
            global_path_point = [path_point.x, path_point.y, 1]
            local_path_point = det_trans_matrix.dot(global_path_point)    

            if local_path_point[0] > 0:
                dis = sqrt(pow(local_path_point[0], 2) + pow(local_path_point[1], 2))
                if dis >= self.lfd:
                    self.forward_point = path_point
                    self.forward_waypoint = i
                    self.is_look_forward_point = True
                    break
        
        if self.is_look_forward_point:
            theta = atan2(local_path_point[1], local_path_point[0])
            steering = atan2((2 * self.vehicle_length * sin(theta)), self.lfd)
            steering *= self.steering_gain
            max_steer = self.max_steer_deg * pi / 180.0
            steering = float(np.clip(steering, -max_steer, max_steer))
            return steering

        return 0.0


class pidControl:
    def __init__(self):
        self.p_gain = 0.5
        self.i_gain = 0.00
        self.d_gain = 0.03
        self.prev_error = 0
        self.i_control = 0
        self.controlTime = 0.02

    def reset(self):
        self.prev_error = 0.0
        self.i_control = 0.0

    def pid(self, target_vel, current_vel):
        error = target_vel - current_vel
        p_control = self.p_gain * error
        self.i_control += self.i_gain * error * self.controlTime
        d_control = self.d_gain * (error - self.prev_error) / self.controlTime
        output = p_control + self.i_control + d_control
        self.prev_error = error
        return output


class velocityPlanning:
    def __init__(self, car_max_speed, road_friction):
        self.car_max_speed = car_max_speed
        self.road_friction = road_friction

    def curvedBaseVelocity(self, global_path, point_num):
        out_vel_plan = []
        path_len = len(global_path.poses)
        
        if path_len < point_num * 2:
            return [self.car_max_speed] * path_len

        for i in range(0, point_num):
            out_vel_plan.append(self.car_max_speed)

        for i in range(point_num, path_len - point_num):
            x_list = []
            y_list = []
            for box in range(-point_num, point_num):
                x = global_path.poses[i+box].pose.position.x
                y = global_path.poses[i+box].pose.position.y
                x_list.append([-2*x, -2*y, 1])
                y_list.append((-x*x) - (y*y))

            x_matrix = np.array(x_list)
            y_matrix = np.array(y_list)
            x_trans = x_matrix.T

            try:
                a_matrix = np.linalg.inv(x_trans.dot(x_matrix)).dot(x_trans).dot(y_matrix)
                a = a_matrix[0]
                b = a_matrix[1]
                c = a_matrix[2]
                r = sqrt(a*a + b*b - c)
                v_max = sqrt(r * 9.8 * self.road_friction)
                
                if v_max > self.car_max_speed:
                    v_max = self.car_max_speed
            except:
                v_max = self.car_max_speed
                
            out_vel_plan.append(v_max)

        for i in range(path_len - point_num, path_len - 10):
            out_vel_plan.append(10.0 / 3.6)

        for i in range(path_len - 10, path_len):
            out_vel_plan.append(0.0)

        return out_vel_plan

if __name__ == '__main__':
    try:
        test_track = pure_pursuit()
    except rospy.ROSInterruptException:
        pass