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
        # anonymous 제거: 중복 실행 시 기존 노드 자동 종료 (유령 노드 방지)
        rospy.init_node('pure_pursuit')

        # ==========================================
        # 런치 파일 파라미터 1:1 매칭 연동
        # ==========================================
        self.control_rate = rospy.get_param("~control_rate", 30.0)
        # 참고: 조향 출력은 vehicle_length × steering_gain 의 곱으로 결정됨
        #       (1.04 × 1.25 = 0.75 × 1.733 -> 동일 거동)
        self.vehicle_length = rospy.get_param("~vehicle_length", 1.04)

        self.min_lfd = rospy.get_param("~min_lfd", 3.0)
        self.max_lfd = rospy.get_param("~max_lfd", 12.0)
        self.lfd_gain = rospy.get_param("~lfd_gain", 0.30)
        self.min_lfd_speed_kph = rospy.get_param("~min_lfd_speed_kph", 10.0)

        self.steering_gain = rospy.get_param("~steering_gain", 1.25)
        self.max_steer_deg = rospy.get_param("~max_steer_deg", 30.0)
        self.steering_rate_limit_deg = rospy.get_param("~steering_rate_limit_deg", 60.0)

        self.target_velocity = rospy.get_param("~target_velocity", 19.5)
        self.road_friction = rospy.get_param("~road_friction", 0.15)
        self.curve_point_num = rospy.get_param("~curve_point_num", 50)

        p_gain = rospy.get_param("~p_gain", 0.5)
        i_gain = rospy.get_param("~i_gain", 0.00)
        d_gain = rospy.get_param("~d_gain", 0.03)

        # 속도 스파이크 필터 파라미터
        self.max_accel_kph_per_s = rospy.get_param("~max_accel_kph_per_s", 15.0)
        self.vel_filter_alpha = rospy.get_param("~vel_filter_alpha", 0.3)

        self.global_path_topic = rospy.get_param("~global_path_topic", "/global_path")
        self.odom_topic = rospy.get_param("~odom_topic", "/odom")
        self.cmd_topic = rospy.get_param("~cmd_topic", "ctrl_cmd_0")

        # ★★★ 회피 관련 파라미터 (15km/h 플랜 기준)
        #    avoidance_offset_m: 부호 규약 -> (+) 왼쪽 회피, (-) 오른쪽 회피
        self.avoidance_offset_m = rospy.get_param("~avoidance_offset_m", -2.61)
        # ★ 진입 오프셋 변화율: 8.6m(15km/h 기준 2.06초) 안에 2.61m 완성 -> 1.27m/s -> 1.3
        self.offset_rate_m_per_s = rospy.get_param("~offset_rate_m_per_s", 1.3)
        # ★ 복귀 오프셋 변화율: 진입보다 느리게 -> 차 뒷부분이 장애물을 확실히 지난 뒤 복귀 완성
        self.return_rate_m_per_s = rospy.get_param("~return_rate_m_per_s", 1.0)
        # ★ 회피 중 속도 캡(km/h): 오프셋이 살아있는 동안 목표속도를 이 값으로 제한
        self.avoidance_speed_kph = rospy.get_param("~avoidance_speed_kph", 15.0)
        self.avoidance_trigger_topic = rospy.get_param("~avoidance_trigger_topic", "/avoidance_trigger")
        self.return_to_path_topic = rospy.get_param("~return_to_path_topic", "/return_to_path")
        # ==========================================

        rospy.Subscriber(self.global_path_topic, Path, self.global_path_callback)
        rospy.Subscriber(self.odom_topic, Odometry, self.odom_callback)
        # ★★★ 디시전 노드의 신호를 직접 구독 (is_avoiding 상태 변수 없이 동작)
        rospy.Subscriber(self.avoidance_trigger_topic, Bool, self.avoidance_trigger_callback, queue_size=1)
        rospy.Subscriber(self.return_to_path_topic, Bool, self.return_to_path_callback, queue_size=1)
        self.ctrl_cmd_pub = rospy.Publisher(self.cmd_topic, CtrlCmd, queue_size=1)

        self.ctrl_cmd_msg = CtrlCmd()
        self.ctrl_cmd_msg.longlCmdType = 2

        self.is_odom = False
        self.is_global_path = False
        self.is_look_forward_point = False

        self.forward_point = Point()
        self.current_postion = Point()

        self.current_velocity_kph = 0.0
        # 필터링된 속도: LFD 계산은 이 값만 사용
        self.filtered_velocity_kph = 0.0
        self.vehicle_yaw = 0.0
        self.current_waypoint = -1
        self.current_steering = 0.0
        self.lfd = self.min_lfd

        # ★★★ 오프셋 상태: target_offset 하나가 회피 상태 역할을 함
        #    trigger 수신 -> target = avoidance_offset_m (래치됨)
        #    return 수신  -> target = 0.0
        #    current_offset은 매 루프 rate limit으로 target을 따라감
        self.target_offset = 0.0
        self.current_offset = 0.0

        self.prev_odom_time = None
        self.prev_odom_x = None
        self.prev_odom_y = None

        self.pid = pidControl()
        self.pid.controlTime = 1.0 / self.control_rate
        self.pid.p_gain = p_gain
        self.pid.i_gain = i_gain
        self.pid.d_gain = d_gain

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
                # ★ 매 루프 오프셋 램프 갱신 (rate limiter)
                self.update_offset()

                self.current_waypoint = self.get_current_waypoint(self.global_path)

                if self.current_waypoint >= 0:
                    self.target_velocity_calc = self.velocity_list[self.current_waypoint] * 3.6
                else:
                    self.target_velocity_calc = self.target_velocity

                # ★★★ 회피 중 속도 캡: 오프셋이 살아있으면(목표 또는 현재) 15km/h로 제한
                if abs(self.target_offset) > 0.01 or abs(self.current_offset) > 0.05:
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

                # ★ 진단 로그: 오프셋 상태 추가 (target/current 동시 확인 -> 램프 동작 검증용)
                rospy.loginfo_throttle(0.5, "[CMD] v_raw=%.1f v_filt=%.1f lfd=%.1f steer=%.1fdeg wp=%d ofs=%.2f/%.2f",
                                       self.current_velocity_kph, self.filtered_velocity_kph,
                                       self.lfd, self.ctrl_cmd_msg.steering * 180.0 / pi,
                                       self.current_waypoint,
                                       self.current_offset, self.target_offset)
                self.ctrl_cmd_pub.publish(self.ctrl_cmd_msg)

            rate.sleep()

    # ★★★ 디시전 신호 콜백: is_avoiding 대신 target_offset 래치 방식
    def avoidance_trigger_callback(self, msg):
        if msg.data:
            self.target_offset = self.avoidance_offset_m

    def return_to_path_callback(self, msg):
        if msg.data:
            self.target_offset = 0.0

    # ★★★ 오프셋 rate limiter: 진입/복귀 변화율 분리
    def update_offset(self):
        dt = 1.0 / self.control_rate
        # 복귀(target이 0으로 향하는 중)면 느린 변화율 사용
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

        # ★★★ 핵심 수정: 속도 스파이크 게이트 + 저역통과(EMA) 필터
        #    속도 널뛰기 -> LFD 널뛰기 -> 조향 사행 차단용
        #    1단계(게이트): 물리적으로 불가능한 가속(max_accel_kph_per_s 초과)은 허용 변화량까지만 반영
        #    2단계(EMA): 통과한 값도 저역통과로 부드럽게 섞음
        if dt > 0.001:
            max_delta = self.max_accel_kph_per_s * dt
            delta = self.current_velocity_kph - self.filtered_velocity_kph
            if abs(delta) > max_delta:
                clipped = self.filtered_velocity_kph + (max_delta if delta > 0 else -max_delta)
            else:
                clipped = self.current_velocity_kph
            self.filtered_velocity_kph = (1.0 - self.vel_filter_alpha) * self.filtered_velocity_kph \
                                         + self.vel_filter_alpha * clipped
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
        # 원시 속도 대신 필터링된 속도로 LFD 계산 -> 전방점 널뛰기 차단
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
            # ★★★ 오프셋 적용: 전방점을 경로 진행 방향의 수직 방향으로 current_offset만큼 평행이동
            #    경로 진행 방향(path_yaw)의 왼쪽 수직 단위벡터 = (-sin, cos)
            #    -> offset (+) = 왼쪽, (-) = 오른쪽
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

            # ★ 진단 로그: 조향 튀는 원인 판별용
            #    정지 상태에서 fwd_local의 y(두 번째 값)가 0 근처가 아니면
            #    -> 차가 경로를 옆에 있다고 인식 중 = yaw 또는 위치 오프셋 문제
            #    (회피 중에는 current_offset만큼 y가 벌어지는 게 정상)
            rospy.loginfo_throttle(0.5, "[PP] yaw=%.1fdeg pos=(%.1f,%.1f) fwd_local=(%.2f,%.2f) theta=%.1fdeg",
                                   self.vehicle_yaw * 180.0 / pi,
                                   self.current_postion.x, self.current_postion.y,
                                   local_path_point[0], local_path_point[1],
                                   theta * 180.0 / pi)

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
