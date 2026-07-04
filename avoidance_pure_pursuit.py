#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, sys
import time
import rospy
import rospkg
from math import cos, sin, pi, sqrt, pow, atan2
from geometry_msgs.msg import Point
from nav_msgs.msg import Odometry, Path
from morai_msgs.msg import CtrlCmd
from std_msgs.msg import Bool
import numpy as np
from tf.transformations import euler_from_quaternion


class pure_pursuit:
    def __init__(self):
        # 유령 노드 방지를 위해 원래 잘 되던 방식인 anonymous=True 혹은 고정 이름 사용
        rospy.init_node('pure_pursuit', anonymous=True)

        # ==========================================
        # 안전을 위해 기본값 및 토픽명을 기존 명세와 100% 일치화
        # ==========================================
        self.control_rate = rospy.get_param("~control_rate", 30.0)
        self.vehicle_length = rospy.get_param("~vehicle_length", 1.04)

        self.min_lfd = rospy.get_param("~min_lfd", 3.0)
        self.max_lfd = rospy.get_param("~max_lfd", 12.0)
        self.lfd_gain = rospy.get_param("~lfd_gain", 0.30)
        self.min_lfd_speed_kph = rospy.get_param("~min_lfd_speed_kph", 10.0)

        self.steering_gain = rospy.get_param("~steering_gain", 1.25)
        self.max_steer_deg = rospy.get_param("~max_steer_deg", 30.0)
        self.steering_rate_limit_deg = rospy.get_param("~steering_rate_limit_deg", 40.0) # 기존 코드의 40도 유지

        self.target_velocity = rospy.get_param("~target_velocity", 19.5)
        self.road_friction = rospy.get_param("~road_friction", 0.15)
        self.curve_point_num = rospy.get_param("~curve_point_num", 50)

        # 속도 스파이크 필터 파라미터
        self.max_accel_kph_per_s = rospy.get_param("~max_accel_kph_per_s", 15.0)
        self.vel_filter_alpha = rospy.get_param("~vel_filter_alpha", 0.3)

        # ★★★ 핵심 수정: 토픽 경로가 꼬이지 않도록 명시적 전역 경로(/) 지정 권장
        self.global_path_topic = rospy.get_param("~global_path_topic", "/global_path")
        self.odom_topic = rospy.get_param("~odom_topic", "/odom")
        self.cmd_topic = rospy.get_param("~cmd_topic", "/ctrl_cmd_0") # 슬래시(/) 추가하여 전역 토픽으로 고정

        # 회피 관련 파라미터
        self.avoidance_offset_m = rospy.get_param("~avoidance_offset_m", -2.61)
        self.offset_rate_m_per_s = rospy.get_param("~offset_rate_m_per_s", 1.3)
        self.return_rate_m_per_s = rospy.get_param("~return_rate_m_per_s", 1.0)
        self.avoidance_speed_kph = rospy.get_param("~avoidance_speed_kph", 15.0)
        self.avoidance_trigger_topic = rospy.get_param("~avoidance_trigger_topic", "/avoidance_trigger")
        self.return_to_path_topic = rospy.get_param("~return_to_path_topic", "/return_to_path")
        # ==========================================

        rospy.Subscriber(self.global_path_topic, Path, self.global_path_callback)
        rospy.Subscriber(self.odom_topic, Odometry, self.odom_callback)
        rospy.Subscriber(self.avoidance_trigger_topic, Bool, self.avoidance_trigger_callback, queue_size=1)
        rospy.Subscriber(self.return_to_path_topic, Bool, self.return_to_path_callback, queue_size=1)
        
        # 안전한 명시적 토픽 Pub
        self.ctrl_cmd_pub = rospy.Publisher(self.cmd_topic, CtrlCmd, queue_size=1)

        self.ctrl_cmd_msg = CtrlCmd()
        self.ctrl_cmd_msg.longlCmdType = 2

        self.is_odom = False
        self.is_global_path = False
        self.is_look_forward_point = False

        self.forward_point = Point()
        self.current_postion = Point()

        self.current_velocity_kph = 0.0
        self.filtered_velocity_kph = 0.0
        self.vehicle_yaw = 0.0
        self.current_waypoint = -1
        self.current_steering = 0.0
        self.lfd = self.min_lfd

        self.target_offset = 0.0
        self.current_offset = 0.0

        self.prev_odom_time = None
        self.prev_odom_x = None
        self.prev_odom_y = None

        self.pid = pidControl()
        self.pid.controlTime = 1.0 / self.control_rate
        self.pid.p_gain = rospy.get_param("~p_gain", 0.5)
        self.pid.i_gain = rospy.get_param("~i_gain", 0.00)
        self.pid.d_gain = rospy.get_param("~d_gain", 0.03)

        self.vel_planning = velocityPlanning(self.target_velocity / 3.6, self.road_friction)

        while True:
            if self.is_global_path == True:
                self.velocity_list = self.vel_planning.curvedBaseVelocity(self.global_path, self.curve_point_num)
                break
            else:
                rospy.loginfo('Waiting global path data')
                time.sleep(0.5)

        rate = rospy.Rate(self.control_rate)
        while not rospy.is_shutdown():
            if self.is_global_path == True and self.is_odom == True:
                # 오프셋 갱신
                self.update_offset()

                self.current_waypoint = self.get_current_waypoint(self.global_path)

                if self.current_waypoint >= 0:
                    self.target_velocity_calc = self.velocity_list[self.current_waypoint] * 3.6
                else:
                    self.target_velocity_calc = self.target_velocity

                # ★ 수치 오차 방지를 위해 threshold를 0.01에서 0.05로 상향 조정하여 불필요한 속도 제한 잠금 방지
                if abs(self.target_offset) > 0.05 or abs(self.current_offset) > 0.05:
                    self.target_velocity_calc = min(self.target_velocity_calc, self.avoidance_speed_kph)

                target_steering = self.calc_pure_pursuit()
                if self.is_look_forward_point:
                    self.current_steering = self.apply_steering_rate_limit(target_steering)
                    self.ctrl_cmd_msg.steering = self.current_steering
                else:
                    rospy.loginfo("no found forward point")
                    self.ctrl_cmd_msg.steering = 0.0
                    self.target_velocity_calc = 0.0

                if self.target_velocity_calc <= 0.1:
                    self.pid.reset()
                    self.ctrl_cmd_msg.longlCmdType = 2
                    self.ctrl_cmd_msg.velocity = 0.0
                    self.ctrl_cmd_msg.accel = 0.0
                    self.ctrl_cmd_msg.brake = 1.0
                else:
                    self.ctrl_cmd_msg.longlCmdType = 2
                    self.ctrl_cmd_msg.velocity = self.target_velocity_calc
                    self.ctrl_cmd_msg.accel = 0.0
                    self.ctrl_cmd_msg.brake = 0.0

                # 출력 확인용 프린트문 (기존 코드가 하던 방식 추가)
                print(f"Steering: {self.ctrl_cmd_msg.steering:.4f} | Target Vel: {self.ctrl_cmd_msg.velocity:.1f}")
                self.ctrl_cmd_pub.publish(self.ctrl_cmd_msg)

            rate.sleep()

    def avoidance_trigger_callback(self, msg):
        if msg.data:
            self.target_offset = self.avoidance_offset_m

    def return_to_path_callback(self, msg):
        if msg.data:
            self.target_offset = 0.0

    def update_offset(self):
        dt = 1.0 / self.control_rate
        if abs(self.target_offset) < abs(self.current_offset):
            rate_limit = self.return_rate_m_per_s
        else:
            rate_limit = self.offset_rate_m_per_s
        max_step = rate_limit * dt
        delta = self.target_offset - self.current_offset
        if abs(delta) <= max_step:
            self.current_offset = self.target_offset
        else:
            self.current_offset += max_step if delta > 0.0 else -max_step

    def odom_callback(self, msg):
        self.is_odom = True
        current_x = msg.pose.pose.position.x
        current_y = msg.pose.pose.position.y

        current_time = msg.header.stamp
        if current_time.to_sec() <= 0.0:
            current_time = rospy.Time.now()

        dt = 0.0
        if self.prev_odom_time is not None:
            dt = (current_time - self.prev_odom_time).to_sec()
            if dt > 0.001:
                dx = current_x - self.prev_odom_x
                dy = current_y - self.prev_odom_y
                pose_velocity_kph = sqrt(dx * dx + dy * dy) / dt * 3.6
                if pose_velocity_kph < 0.05:
                    pose_velocity_kph = 0.0
            else:
                pose_velocity_kph = 0.0
        else:
            pose_velocity_kph = 0.0

        self.prev_odom_time = current_time
        self.prev_odom_x = current_x
        self.prev_odom_y = current_y

        self.current_postion.x = current_x
        self.current_postion.y = current_y

        odom_quaternion = (msg.pose.pose.orientation.x, msg.pose.pose.orientation.y, msg.pose.pose.orientation.z, msg.pose.pose.orientation.w)
        _, _, self.vehicle_yaw = euler_from_quaternion(odom_quaternion)

        vx = msg.twist.twist.linear.x
        vy = msg.twist.twist.linear.y
        twist_velocity_kph = sqrt(vx**2 + vy**2) * 3.6

        if twist_velocity_kph > 0.05:
            self.current_velocity_kph = twist_velocity_kph
        else:
            self.current_velocity_kph = pose_velocity_kph

        # 필터 초기화 버그 수정: filtered 값이 0일 때는 현재 속도를 즉시 동기화하도록 함
        if self.filtered_velocity_kph == 0.0 and self.current_velocity_kph > 0.1:
            self.filtered_velocity_kph = self.current_velocity_kph
        elif dt > 0.001:
            max_delta = self.max_accel_kph_per_s * dt
            delta = self.current_velocity_kph - self.filtered_velocity_kph
            if abs(delta) > max_delta:
                clipped = self.filtered_velocity_kph + (max_delta if delta > 0 else -max_delta)
            else:
                clipped = self.current_velocity_kph
            self.filtered_velocity_kph = (1.0 - self.vel_filter_alpha) * self.filtered_velocity_kph + self.vel_filter_alpha * clipped
        else:
            self.filtered_velocity_kph = self.current_velocity_kph

    def global_path_callback(self, msg):
        if not self.is_global_path:
            self.global_path = msg
            self.is_global_path = True

    def get_current_waypoint(self, global_path):
        min_dist = float('inf')
        currnet_waypoint = -1

        if len(global_path.poses) == 0:
            return currnet_waypoint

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
                currnet_waypoint = i

        self.prev_waypoint = currnet_waypoint
        return currnet_waypoint

    def calc_pure_pursuit(self):
        virtual_vel = max(self.filtered_velocity_kph, self.min_lfd_speed_kph)
        self.lfd = self.lfd_gain * virtual_vel

        if self.lfd < self.min_lfd:
            self.lfd = self.min_lfd
        elif self.lfd > self.max_lfd:
            self.lfd = self.max_lfd

        vehicle_position = self.current_postion
        self.is_look_forward_point = False

        translation = [vehicle_position.x, vehicle_position.y]

        trans_matrix = np.array([
            [cos(self.vehicle_yaw), -sin(self.vehicle_yaw), translation[0]],
            [sin(self.vehicle_yaw), cos(self.vehicle_yaw), translation[1]],
            [0, 0, 1]
        ])

        det_trans_matrix = np.linalg.inv(trans_matrix)

        start_idx = self.current_waypoint if self.current_waypoint != -1 else 0

        found_idx = -1
        for i in range(start_idx, len(self.global_path.poses)):
            path_point = self.global_path.poses[i].pose.position

            global_path_point = [path_point.x, path_point.y, 1]
            local_path_point = det_trans_matrix.dot(global_path_point)

            if local_path_point[0] > 0:
                dis = sqrt(pow(local_path_point[0], 2) + pow(local_path_point[1], 2))
                if dis >= self.lfd:
                    self.forward_point = path_point
                    self.is_look_forward_point = True
                    found_idx = i
                    break

        if self.is_look_forward_point:
            if abs(self.current_offset) > 0.001:
                if found_idx + 1 < len(self.global_path.poses):
                    nxt = self.global_path.poses[found_idx + 1].pose.position
                    path_yaw = atan2(nxt.y - self.forward_point.y, nxt.x - self.forward_point.x)
                else:
                    prv = self.global_path.poses[found_idx - 1].pose.position
                    path_yaw = atan2(self.forward_point.y - prv.y, self.forward_point.x - prv.x)

                offset_x = self.forward_point.x - self.current_offset * sin(path_yaw)
                offset_y = self.forward_point.y + self.current_offset * cos(path_yaw)
                local_path_point = det_trans_matrix.dot([offset_x, offset_y, 1])

            theta = atan2(local_path_point[1], local_path_point[0])

            steering = atan2((2 * self.vehicle_length * sin(theta)), self.lfd)
            steering *= self.steering_gain
            max_steer = self.max_steer_deg * pi / 180.0
            steering = float(np.clip(steering, -max_steer, max_steer))
            return steering

        return 0.0

    def apply_steering_rate_limit(self, target_steering):
        max_step = (self.steering_rate_limit_deg * pi / 180.0) / self.control_rate
        delta = target_steering - self.current_steering
        if abs(delta) <= max_step:
            return target_steering
        return self.current_steering + (max_step if delta > 0.0 else -max_step)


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
    def __init__(self, car_max_speed, road_friciton):
        self.car_max_speed = car_max_speed
        self.road_friction = road_friciton

    def curvedBaseVelocity(self, gloabl_path, point_num):
        out_vel_plan = []
        path_len = len(gloabl_path.poses)

        if path_len < point_num * 2:
            return [self.car_max_speed] * path_len

        for i in range(0, point_num):
            out_vel_plan.append(self.car_max_speed)

        for i in range(point_num, path_len - point_num):
            x_list = []
            y_list = []
            for box in range(-point_num, point_num):
                x = gloabl_path.poses[i+box].pose.position.x
                y = gloabl_path.poses[i+box].pose.position.y
                x_list.append([-2 * x, -2 * y, 1])
                y_list.append((-x * x) - (y * y))

            x_matrix = np.array(x_list)
            y_matrix = np.array(y_list)
            x_trans = x_matrix.T

            try:
                a_matrix = np.linalg.inv(x_trans.dot(x_matrix)).dot(x_trans).dot(y_matrix)
                a = a_matrix[0]
                b = a_matrix[1]
                c = a_matrix[2]
                r = sqrt(a * a + b * b - c)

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
