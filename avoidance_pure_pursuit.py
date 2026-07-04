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
        rospy.init_node('pure_pursuit', anonymous=True)

        # ==========================================
        # 런치 파일 파라미터 연동 및 기본값 세팅
        # ==========================================
        self.control_rate = rospy.get_param("~control_rate", 30.0)
        self.vehicle_length = rospy.get_param("~vehicle_length", 1.04)

        self.min_lfd = rospy.get_param("~min_lfd", 3.0)
        self.max_lfd = rospy.get_param("~max_lfd", 12.0)
        self.lfd_gain = rospy.get_param("~lfd_gain", 0.30)
        self.min_lfd_speed_kph = rospy.get_param("~min_lfd_speed_kph", 10.0)

        self.steering_gain = rospy.get_param("~steering_gain", 1.25)
        self.max_steer_deg = rospy.get_param("~max_steer_deg", 30.0)
        self.steering_rate_limit_deg = rospy.get_param("~steering_rate_limit_deg", 60.0) # 회피용 60도 유지

        self.target_velocity = rospy.get_param("~target_velocity", 19.5)
        self.road_friction = rospy.get_param("~road_friction", 0.15)
        self.curve_point_num = rospy.get_param("~curve_point_num", 50)

        self.global_path_topic = rospy.get_param("~global_path_topic", "/global_path")
        self.odom_topic = rospy.get_param("~odom_topic", "/odom")
        self.cmd_topic = rospy.get_param("~cmd_topic", "/ctrl_cmd_0")

        # [회피 핵심 파라미터]
        self.avoidance_offset_m = rospy.get_param("~avoidance_offset_m", -2.61)
        self.offset_rate_m_per_s = rospy.get_param("~offset_rate_m_per_s", 1.3)
        self.return_rate_m_per_s = rospy.get_param("~return_rate_m_per_s", 1.0)
        self.avoidance_speed_kph = rospy.get_param("~avoidance_speed_kph", 15.0)
        self.avoidance_trigger_topic = rospy.get_param("~avoidance_trigger_topic", "/avoidance_trigger")
        self.return_to_path_topic = rospy.get_param("~return_to_path_topic", "/return_to_path")
        # ==========================================

        # 데이터 구독 및 발행 설정
        rospy.Subscriber(self.global_path_topic, Path, self.global_path_callback)
        rospy.Subscriber(self.odom_topic, Odometry, self.odom_callback)
        rospy.Subscriber(self.avoidance_trigger_topic, Bool, self.avoidance_trigger_callback, queue_size=1)
        rospy.Subscriber(self.return_to_path_topic, Bool, self.return_to_path_callback, queue_size=1)
        
        self.ctrl_cmd_pub = rospy.Publisher(self.cmd_topic, CtrlCmd, queue_size=1)

        self.ctrl_cmd_msg = CtrlCmd()

        # 상태 변수 초기화
        self.is_odom = False
        self.is_global_path = False
        self.is_look_forward_point = False

        self.forward_point = Point()
        self.current_postion = Point()

        self.current_velocity_kph = 0.0
        self.vehicle_yaw = 0.0
        self.current_waypoint = -1
        self.current_steering = 0.0
        self.lfd = self.min_lfd

        # 동적 오프셋 변수
        self.target_offset = 0.0
        self.current_offset = 0.0

        # 속도 계산용 변수 백업
        self.prev_odom_time = None
        self.prev_odom_x = None
        self.prev_odom_y = None

        # PID 및 제어 속도 계획 클래스 생성
        self.pid = pidControl()
        self.pid.controlTime = 1.0 / self.control_rate
        self.pid.p_gain = rospy.get_param("~p_gain", 0.5)
        self.pid.i_gain = rospy.get_param("~i_gain", 0.00)
        self.pid.d_gain = rospy.get_param("~d_gain", 0.03)

        self.vel_planning = velocityPlanning(self.target_velocity / 3.6, self.road_friction)

        # 글로벌 패스 대기 루프
        while not rospy.is_shutdown():
            if self.is_global_path == True:
                self.velocity_list = self.vel_planning.curvedBaseVelocity(self.global_path, self.curve_point_num)
                break
            else:
                rospy.loginfo('Waiting global path data')
                time.sleep(0.5)

        rate = rospy.Rate(self.control_rate)
        while not rospy.is_shutdown():
            if self.is_global_path == True and self.is_odom == True:
                
                # 1. 오프셋 갱신 및 현재 웨이포인트 서치
                self.update_offset()
                self.current_waypoint = self.get_current_waypoint(self.global_path)

                if self.current_waypoint >= 0:
                    self.target_velocity_calc = self.velocity_list[self.current_waypoint] * 3.6
                else:
                    self.target_velocity_calc = self.target_velocity

                # 2. 회피 구동 중 안전 속도 캡핑 제어 (Threshold: 0.05m)
                if abs(self.target_offset) > 0.05 or abs(self.current_offset) > 0.05:
                    self.target_velocity_calc = min(self.target_velocity_calc, self.avoidance_speed_kph)

                # 3. 횡방향 조향 계산 (회피 오프셋이 적용된 Pure Pursuit)
                target_steering = self.calc_pure_pursuit()
                if self.is_look_forward_point:
                    self.current_steering = self.apply_steering_rate_limit(target_steering)
                    self.ctrl_cmd_msg.steering = self.current_steering
                else:
                    rospy.loginfo("no found forward point")
                    self.ctrl_cmd_msg.steering = 0.0
                    self.target_velocity_calc = 0.0

                # 4. 종방향 가감속 제어 교정 (longlCmdType = 1 페달 제어 모드)
                if self.target_velocity_calc <= 0.1:
                    self.pid.reset()
                    self.ctrl_cmd_msg.longlCmdType = 1
                    self.ctrl_cmd_msg.velocity = 0.0
                    self.ctrl_cmd_msg.accel = 0.0
                    self.ctrl_cmd_msg.brake = 1.0  # 정지 시 강력 브레이크 체킹
                else:
                    # m/s 단위로 PID 제어 연산 수행
                    pid_output = self.pid.pid(self.target_velocity_calc / 3.6, self.current_velocity_kph / 3.6)
                    
                    self.ctrl_cmd_msg.longlCmdType = 1
                    self.ctrl_cmd_msg.velocity = self.target_velocity_calc
                    
                    if pid_output > 0.0:
                        self.ctrl_cmd_msg.accel = min(pid_output, 1.0)
                        self.ctrl_cmd_msg.brake = 0.0
                    else:
                        self.ctrl_cmd_msg.accel = 0.0
                        self.ctrl_cmd_msg.brake = min(abs(pid_output), 1.0)

                # 상태 디버그 프린트 및 발행
                print(f"Steer: {self.ctrl_cmd_msg.steering:.4f} | Target: {self.ctrl_cmd_
