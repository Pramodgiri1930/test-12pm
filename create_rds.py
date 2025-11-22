import boto3
import botocore
import time
import sys
import argparse
import getpass

# Minimal script to create an RDS DB instance (MySQL/Postgres).
# Configure AWS credentials via environment, ~/.aws/credentials, or IAM role.

def ensure_security_group(ec2, vpc_id, sg_name, db_port, description="RDS SG"):
	# try to find existing SG by name tag
	filters = [{'Name': 'vpc-id', 'Values': [vpc_id]}, {'Name': 'group-name', 'Values': [sg_name]}]
	resp = ec2.describe_security_groups(Filters=filters)
	if resp['SecurityGroups']:
		return resp['SecurityGroups'][0]['GroupId']
	# create SG
	try:
		sg = ec2.create_security_group(GroupName=sg_name, Description=description, VpcId=vpc_id)
		sg_id = sg['GroupId']
		ec2.authorize_security_group_ingress(GroupId=sg_id, IpPermissions=[
			{'IpProtocol': 'tcp', 'FromPort': db_port, 'ToPort': db_port, 'IpRanges': [{'CidrIp': '0.0.0.0/0'}]}
		])
		return sg_id
	except botocore.exceptions.ClientError as e:
		print("Error creating security group:", e)
		raise

def ensure_db_subnet_group(rds, name, subnet_ids, description="Subnet group for RDS"):
	try:
		resp = rds.describe_db_subnet_groups(DBSubnetGroupName=name)
		return resp['DBSubnetGroups'][0]['DBSubnetGroupName']
	except botocore.exceptions.ClientError as e:
		if 'DBSubnetGroupNotFound' not in str(e):
			raise
	# create
	rds.create_db_subnet_group(DBSubnetGroupName=name, DBSubnetGroupDescription=description, SubnetIds=subnet_ids)
	return name

def find_default_vpc_and_subnets(ec2):
	vpcs = ec2.describe_vpcs(Filters=[{'Name': 'isDefault', 'Values': ['true']}])['Vpcs']
	if vpcs:
		vpc_id = vpcs[0]['VpcId']
	else:
		# fallback: pick first VPC
		vpcs_all = ec2.describe_vpcs()['Vpcs']
		if not vpcs_all:
			raise RuntimeError("No VPCs found in account/region.")
		vpc_id = vpcs_all[0]['VpcId']
	subnets = ec2.describe_subnets(Filters=[{'Name': 'vpc-id', 'Values': [vpc_id]}])['Subnets']
	subnet_ids = [s['SubnetId'] for s in subnets][:2]
	return vpc_id, subnet_ids

def main():
	parser = argparse.ArgumentParser(description="Create an RDS DB instance (boto3).")
	parser.add_argument('--region', default=None)
	parser.add_argument('--engine', default='mysql', choices=['mysql','postgres'], help='DB engine')
	parser.add_argument('--db-identifier', required=True)
	parser.add_argument('--db-name', required=True)
	parser.add_argument('--db-user', required=True)
	parser.add_argument('--db-password', default=None)
	parser.add_argument('--allocated-storage', type=int, default=20)
	parser.add_argument('--db-instance-class', default='db.t3.micro')
	parser.add_argument('--public', action='store_true', help='Make DB publicly accessible')
	parser.add_argument('--port', type=int, default=None)
	parser.add_argument('--profile', default=None, help='AWS CLI profile name')
	args = parser.parse_args()

	if args.profile:
		session = boto3.Session(profile_name=args.profile, region_name=args.region)
	else:
		session = boto3.Session(region_name=args.region)

	ec2 = session.client('ec2')
	rds = session.client('rds')

	db_port = args.port or (3306 if args.engine=='mysql' else 5432)

	if not args.db_password:
		args.db_password = getpass.getpass("Enter DB master password (will not be shown): ")

	# discover VPC/subnets
	vpc_id, subnet_ids = find_default_vpc_and_subnets(ec2)
	print("Using VPC:", vpc_id, "subnets:", subnet_ids)

	# create security group
	sg_name = f"rds-sg-{args.db_identifier}"
	sg_id = ensure_security_group(ec2, vpc_id, sg_name, db_port)
	print("Using security group:", sg_id)

	# create DB subnet group
	subnet_group_name = f"rds-subnet-{args.db_identifier}"
	ensure_db_subnet_group(rds, subnet_group_name, subnet_ids)
	print("Using DB subnet group:", subnet_group_name)

	# create DB instance
	try:
		print("Creating DB instance (this may take many minutes)...")
		create_kwargs = dict(
			DBInstanceIdentifier=args.db_identifier,
			AllocatedStorage=args.allocated_storage,
			DBInstanceClass=args.db_instance_class,
			Engine=args.engine,
			MasterUsername=args.db_user,
			MasterUserPassword=args.db_password,
			Port=db_port,
			DBSubnetGroupName=subnet_group_name,
			VpcSecurityGroupIds=[sg_id],
			PubliclyAccessible=args.public,
			MultiAZ=False,
			StorageType='gp2',
			StorageEncrypted=False,
			BackupRetentionPeriod=7,
			Tags=[{'Key':'CreatedBy','Value':'create_rds_script'}]
		)
		# optional parameter for initial database name
		if args.db_name:
			create_kwargs['DBName'] = args.db_name

		rds.create_db_instance(**create_kwargs)
	except botocore.exceptions.ClientError as e:
		print("Error creating DB instance:", e)
		sys.exit(1)

	# wait until available
	waiter = rds.get_waiter('db_instance_available')
	print("Waiting for DB instance to become available...")
	try:
		waiter.wait(DBInstanceIdentifier=args.db_identifier, WaiterConfig={'Delay': 30, 'MaxAttempts': 60})
	except botocore.exceptions.WaiterError as e:
		print("Waiter failed or timed out:", e)
		# still try to describe to get status
	desc = rds.describe_db_instances(DBInstanceIdentifier=args.db_identifier)
	db = desc['DBInstances'][0]
	endpoint = db.get('Endpoint', {}).get('Address')
	port = db.get('Endpoint', {}).get('Port')
	status = db.get('DBInstanceStatus')
	print(f"DB status: {status}")
	if endpoint:
		print(f"Endpoint: {endpoint}:{port}")
	else:
		print("Endpoint not available yet. Check the RDS console for details.")

if __name__ == '__main__':
	main()
