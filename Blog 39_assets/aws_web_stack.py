#!/usr/bin/env python3
"""
AWS EC2 + Application Load Balancer deployment using Boto3.

Creates:
- EC2 key pair and local .pem file
- ALB security group (HTTP 80 from anywhere)
- EC2 security group (SSH 22 from your public IP, HTTP 80 from ALB only)
- Amazon Linux 2023 EC2 instance
- Apache website from a ZIP URL
- Application Load Balancer
- Target group and listener
- Registers EC2 instance and waits for target health
- Saves created resource IDs to deployment_state.json

Cleanup:
    python aws_web_stack.py --cleanup

Requirements:
    pip install boto3
    aws configure
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError

REGION = "us-east-1"
PROJECT_NAME = "photo-folio"
WEBSITE_ZIP_URL = "https://www.tooplate.com/zip-templates/2134_gotto_job.zip"
WEBSITE_FOLDER_NAME = "2134_gotto_job"
INSTANCE_TYPE = "t2.micro"
SSH_PORT = 22
HTTP_PORT = 80
STATE_FILE = Path("deployment_state.json")


def safe_name(value: str, max_length: int) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9-]", "-", value)
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    return cleaned[:max_length]


def get_public_ip_cidr() -> str:
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as response:
        ip = response.read().decode("utf-8").strip()
    if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip):
        raise RuntimeError(f"Unexpected public IP response: {ip!r}")
    return f"{ip}/32"


def get_default_vpc_and_subnets(ec2: Any) -> tuple[str, list[str]]:
    vpcs = ec2.describe_vpcs(
        Filters=[{"Name": "is-default", "Values": ["true"]}]
    )["Vpcs"]
    if not vpcs:
        raise RuntimeError(
            f"No default VPC was found in {REGION}. Create one or use your own VPC."
        )

    vpc_id = vpcs[0]["VpcId"]
    subnets = ec2.describe_subnets(
        Filters=[
            {"Name": "vpc-id", "Values": [vpc_id]},
            {"Name": "default-for-az", "Values": ["true"]},
        ]
    )["Subnets"]

    subnet_by_az: dict[str, str] = {}
    for subnet in subnets:
        subnet_by_az.setdefault(subnet["AvailabilityZone"], subnet["SubnetId"])

    subnet_ids = list(subnet_by_az.values())
    if len(subnet_ids) < 2:
        raise RuntimeError(
            "An Application Load Balancer requires subnets in at least two Availability Zones."
        )
    return vpc_id, subnet_ids


def get_latest_amazon_linux_2023_ami(ssm: Any) -> str:
    parameter_name = (
        "/aws/service/ami-amazon-linux-latest/"
        "al2023-ami-kernel-default-x86_64"
    )
    return ssm.get_parameter(Name=parameter_name)["Parameter"]["Value"]


def build_user_data() -> str:
    if WEBSITE_ZIP_URL.startswith("PASTE_"):
        raise ValueError("Set WEBSITE_ZIP_URL to the direct Tooplate ZIP URL.")
    if WEBSITE_FOLDER_NAME.startswith("PASTE_"):
        raise ValueError("Set WEBSITE_FOLDER_NAME to the extracted folder name.")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", WEBSITE_FOLDER_NAME):
        raise ValueError("Invalid WEBSITE_FOLDER_NAME.")

    return f"""#!/bin/bash
set -euxo pipefail

dnf update -y
dnf install -y httpd wget unzip
systemctl enable --now httpd

cd /tmp
wget -O website.zip \"{WEBSITE_ZIP_URL}\"
rm -rf website-extracted
mkdir -p website-extracted
unzip -o website.zip -d website-extracted

rm -rf /var/www/html/*
cp -R \"website-extracted/{WEBSITE_FOLDER_NAME}/.\" /var/www/html/
chown -R apache:apache /var/www/html
restorecon -Rv /var/www/html || true
systemctl restart httpd
"""


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        raise FileNotFoundError(f"{STATE_FILE} was not found.")
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def wait_for_target_healthy(
    elbv2: Any,
    target_group_arn: str,
    instance_id: str,
    timeout_seconds: int = 600,
) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        response = elbv2.describe_target_health(
            TargetGroupArn=target_group_arn,
            Targets=[{"Id": instance_id, "Port": HTTP_PORT}],
        )
        descriptions = response["TargetHealthDescriptions"]
        if descriptions:
            health = descriptions[0]["TargetHealth"]
            state = health["State"]
            reason = health.get("Reason", "")
            description = health.get("Description", "")
            print(f"Target health: {state} {reason} {description}".strip())
            if state == "healthy":
                return
            if state in {"unused", "unavailable"}:
                raise RuntimeError(
                    f"Target cannot become healthy: {state} {reason} {description}"
                )
        time.sleep(15)
    raise TimeoutError("The EC2 target did not become healthy in time.")


def deploy() -> None:
    timestamp = time.strftime("%Y%m%d%H%M%S")
    base_name = safe_name(f"{PROJECT_NAME}-{timestamp}", 24)

    key_name = safe_name(f"{base_name}-key", 255)
    instance_sg_name = safe_name(f"{base_name}-ec2-sg", 255)
    alb_sg_name = safe_name(f"{base_name}-alb-sg", 255)
    target_group_name = safe_name(f"{base_name}-tg", 32)
    alb_name = safe_name(f"{base_name}-alb", 32)
    instance_name = safe_name(f"{base_name}-instance", 255)
    pem_path = Path(f"{key_name}.pem")

    session = boto3.Session(region_name=REGION)
    ec2 = session.client("ec2")
    elbv2 = session.client("elbv2")
    ssm = session.client("ssm")
    sts = session.client("sts")

    state: dict[str, Any] = {
        "region": REGION,
        "project_name": PROJECT_NAME,
        "key_name": key_name,
        "pem_path": str(pem_path),
    }
    save_state(state)

    print(f"AWS account: {sts.get_caller_identity()['Account']}")
    print(f"Region: {REGION}")

    vpc_id, subnet_ids = get_default_vpc_and_subnets(ec2)
    instance_subnet_id = subnet_ids[0]
    ami_id = get_latest_amazon_linux_2023_ami(ssm)
    my_ip_cidr = get_public_ip_cidr()

    state.update({
        "vpc_id": vpc_id,
        "subnet_ids": subnet_ids,
        "instance_subnet_id": instance_subnet_id,
        "ami_id": ami_id,
        "my_ip_cidr": my_ip_cidr,
    })
    save_state(state)

    print(f"Default VPC: {vpc_id}")
    print(f"ALB subnets: {', '.join(subnet_ids)}")
    print(f"Your SSH CIDR: {my_ip_cidr}")
    print(f"Amazon Linux 2023 AMI: {ami_id}")

    print("\n1. Creating EC2 key pair...")
    key_response = ec2.create_key_pair(
        KeyName=key_name,
        KeyType="rsa",
        KeyFormat="pem",
        TagSpecifications=[{
            "ResourceType": "key-pair",
            "Tags": [{"Key": "Project", "Value": PROJECT_NAME}],
        }],
    )
    pem_path.write_text(key_response["KeyMaterial"], encoding="utf-8")
    os.chmod(pem_path, stat.S_IRUSR)
    print(f"Private key saved to: {pem_path}")

    print("\n2. Creating ALB security group...")
    alb_sg = ec2.create_security_group(
        GroupName=alb_sg_name,
        Description=f"{PROJECT_NAME} ALB security group",
        VpcId=vpc_id,
        TagSpecifications=[{
            "ResourceType": "security-group",
            "Tags": [
                {"Key": "Name", "Value": alb_sg_name},
                {"Key": "Project", "Value": PROJECT_NAME},
            ],
        }],
    )
    alb_sg_id = alb_sg["GroupId"]
    state["alb_security_group_id"] = alb_sg_id
    save_state(state)

    ec2.authorize_security_group_ingress(
        GroupId=alb_sg_id,
        IpPermissions=[{
            "IpProtocol": "tcp",
            "FromPort": HTTP_PORT,
            "ToPort": HTTP_PORT,
            "IpRanges": [{
                "CidrIp": "0.0.0.0/0",
                "Description": "Public HTTP access",
            }],
        }],
    )

    print("\n3. Creating EC2 security group...")
    instance_sg = ec2.create_security_group(
        GroupName=instance_sg_name,
        Description=f"{PROJECT_NAME} EC2 security group",
        VpcId=vpc_id,
        TagSpecifications=[{
            "ResourceType": "security-group",
            "Tags": [
                {"Key": "Name", "Value": instance_sg_name},
                {"Key": "Project", "Value": PROJECT_NAME},
            ],
        }],
    )
    instance_sg_id = instance_sg["GroupId"]
    state["instance_security_group_id"] = instance_sg_id
    save_state(state)

    ec2.authorize_security_group_ingress(
        GroupId=instance_sg_id,
        IpPermissions=[
            {
                "IpProtocol": "tcp",
                "FromPort": SSH_PORT,
                "ToPort": SSH_PORT,
                "IpRanges": [{
                    "CidrIp": my_ip_cidr,
                    "Description": "SSH from current public IP",
                }],
            },
            {
                "IpProtocol": "tcp",
                "FromPort": HTTP_PORT,
                "ToPort": HTTP_PORT,
                "UserIdGroupPairs": [{
                    "GroupId": alb_sg_id,
                    "Description": "HTTP from ALB only",
                }],
            },
        ],
    )

    print("\n4. Launching EC2 instance...")
    run_response = ec2.run_instances(
        ImageId=ami_id,
        InstanceType=INSTANCE_TYPE,
        KeyName=key_name,
        SecurityGroupIds=[instance_sg_id],
        SubnetId=instance_subnet_id,
        MinCount=1,
        MaxCount=1,
        UserData=build_user_data(),
        TagSpecifications=[{
            "ResourceType": "instance",
            "Tags": [
                {"Key": "Name", "Value": instance_name},
                {"Key": "Project", "Value": PROJECT_NAME},
            ],
        }],
    )
    instance_id = run_response["Instances"][0]["InstanceId"]
    state["instance_id"] = instance_id
    save_state(state)

    print(f"Instance created: {instance_id}")
    ec2.get_waiter("instance_running").wait(InstanceIds=[instance_id])
    ec2.get_waiter("instance_status_ok").wait(InstanceIds=[instance_id])
    print("Instance is running and passed status checks.")

    print("\n5. Creating target group...")
    tg_response = elbv2.create_target_group(
        Name=target_group_name,
        Protocol="HTTP",
        Port=HTTP_PORT,
        VpcId=vpc_id,
        TargetType="instance",
        HealthCheckProtocol="HTTP",
        HealthCheckPath="/",
        HealthCheckPort="traffic-port",
        HealthyThresholdCount=2,
        UnhealthyThresholdCount=3,
        HealthCheckTimeoutSeconds=5,
        HealthCheckIntervalSeconds=15,
        Matcher={"HttpCode": "200-399"},
        Tags=[
            {"Key": "Name", "Value": target_group_name},
            {"Key": "Project", "Value": PROJECT_NAME},
        ],
    )
    target_group_arn = tg_response["TargetGroups"][0]["TargetGroupArn"]
    state["target_group_arn"] = target_group_arn
    save_state(state)

    print("\n6. Creating Application Load Balancer...")
    alb_response = elbv2.create_load_balancer(
        Name=alb_name,
        Subnets=subnet_ids,
        SecurityGroups=[alb_sg_id],
        Scheme="internet-facing",
        Type="application",
        IpAddressType="ipv4",
        Tags=[
            {"Key": "Name", "Value": alb_name},
            {"Key": "Project", "Value": PROJECT_NAME},
        ],
    )
    load_balancer = alb_response["LoadBalancers"][0]
    load_balancer_arn = load_balancer["LoadBalancerArn"]
    load_balancer_dns = load_balancer["DNSName"]
    state.update({
        "load_balancer_arn": load_balancer_arn,
        "load_balancer_dns": load_balancer_dns,
    })
    save_state(state)

    elbv2.get_waiter("load_balancer_available").wait(
        LoadBalancerArns=[load_balancer_arn]
    )
    print("Load balancer is available.")

    print("\n7. Registering EC2 instance...")
    elbv2.register_targets(
        TargetGroupArn=target_group_arn,
        Targets=[{"Id": instance_id, "Port": HTTP_PORT}],
    )

    print("\n8. Creating HTTP listener...")
    listener_response = elbv2.create_listener(
        LoadBalancerArn=load_balancer_arn,
        Protocol="HTTP",
        Port=HTTP_PORT,
        DefaultActions=[{
            "Type": "forward",
            "TargetGroupArn": target_group_arn,
        }],
    )
    listener_arn = listener_response["Listeners"][0]["ListenerArn"]
    state["listener_arn"] = listener_arn
    save_state(state)

    print("\n9. Waiting for target health...")
    wait_for_target_healthy(elbv2, target_group_arn, instance_id)

    print("\nDeployment completed successfully.")
    print(f"Website URL: http://{load_balancer_dns}")
    print(f"State saved to: {STATE_FILE}")
    print(f"Cleanup command: python {Path(__file__).name} --cleanup")


def cleanup() -> None:
    state = load_state()
    region = state.get("region", REGION)
    session = boto3.Session(region_name=region)
    ec2 = session.client("ec2")
    elbv2 = session.client("elbv2")

    listener_arn = state.get("listener_arn")
    load_balancer_arn = state.get("load_balancer_arn")
    target_group_arn = state.get("target_group_arn")
    instance_id = state.get("instance_id")
    instance_sg_id = state.get("instance_security_group_id")
    alb_sg_id = state.get("alb_security_group_id")
    key_name = state.get("key_name")
    pem_path = Path(state["pem_path"]) if state.get("pem_path") else None

    print(f"Cleaning resources in {region}...")

    if listener_arn:
        try:
            print("Deleting listener...")
            elbv2.delete_listener(ListenerArn=listener_arn)
        except ClientError as error:
            print(f"Listener cleanup warning: {error}")

    if load_balancer_arn:
        try:
            print("Deleting load balancer...")
            elbv2.delete_load_balancer(LoadBalancerArn=load_balancer_arn)
            elbv2.get_waiter("load_balancers_deleted").wait(
                LoadBalancerArns=[load_balancer_arn]
            )
        except ClientError as error:
            print(f"Load balancer cleanup warning: {error}")

    if target_group_arn:
        for attempt in range(12):
            try:
                print("Deleting target group...")
                elbv2.delete_target_group(TargetGroupArn=target_group_arn)
                break
            except ClientError as error:
                if attempt == 11:
                    print(f"Target group cleanup warning: {error}")
                time.sleep(10)

    if instance_id:
        try:
            print("Terminating EC2 instance...")
            ec2.terminate_instances(InstanceIds=[instance_id])
            ec2.get_waiter("instance_terminated").wait(InstanceIds=[instance_id])
        except ClientError as error:
            print(f"Instance cleanup warning: {error}")

    time.sleep(10)

    for label, group_id in [
        ("EC2 security group", instance_sg_id),
        ("ALB security group", alb_sg_id),
    ]:
        if group_id:
            for attempt in range(12):
                try:
                    print(f"Deleting {label}...")
                    ec2.delete_security_group(GroupId=group_id)
                    break
                except ClientError as error:
                    if attempt == 11:
                        print(f"{label} cleanup warning: {error}")
                    time.sleep(10)

    if key_name:
        try:
            print("Deleting EC2 key pair...")
            ec2.delete_key_pair(KeyName=key_name)
        except ClientError as error:
            print(f"Key-pair cleanup warning: {error}")

    if pem_path and pem_path.exists():
        pem_path.unlink()
        print(f"Deleted local private key: {pem_path}")

    if STATE_FILE.exists():
        STATE_FILE.unlink()

    print("Cleanup completed.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Deploy or clean an EC2 website behind an ALB."
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Delete resources recorded in deployment_state.json.",
    )
    args = parser.parse_args()

    try:
        cleanup() if args.cleanup else deploy()
    except NoCredentialsError:
        print("AWS credentials were not found. Run 'aws configure'.", file=sys.stderr)
        sys.exit(1)
    except (ClientError, BotoCoreError) as error:
        print(f"AWS error: {error}", file=sys.stderr)
        print(
            f"Run 'python {Path(__file__).name} --cleanup' to remove partial resources.",
            file=sys.stderr,
        )
        sys.exit(1)
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        print(
            f"Run 'python {Path(__file__).name} --cleanup' if the state file exists.",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()