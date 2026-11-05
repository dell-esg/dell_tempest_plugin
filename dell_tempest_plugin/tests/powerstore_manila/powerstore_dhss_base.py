# Copyright 2026 Dell Inc.
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Shared helpers for the PowerStore Manila DHSS=True functional suites.

The suites drive a *live* Manila + PowerStore deployment end to end and
verify every Manila-visible result against the PowerStore REST API.

Environment (all optional, sensible defaults are discovered):

  POWERSTORE_DHSS_NEUTRON_NET_ID      Neutron flat/vlan network for tests
  POWERSTORE_DHSS_NEUTRON_SUBNET_ID   Subnet of that network
  POWERSTORE_DHSS_NEUTRON_SUBNET2_ID  Second IPv4 subnet, same network
  POWERSTORE_DHSS_NEUTRON_SUBNET6_ID  IPv6 subnet, same network

Defaults: network ``ps-dhss-vlan344`` with subnets ``ps-dhss-vlan344-subnet``,
``ps-dhss-vlan344-subnet2`` and ``ps-dhss-vlan344-subnet-v6``.

Cleanup contract: every share network created by a test is registered with
``_cleanup_network`` which force-removes snapshots, shares, share servers,
extra subnets, the share network itself and finally any NAS server that
Manila left behind on the array.  Backend objects created directly on the
array by a test are removed by their own cleanup registered after the network
cleanup, so they are always removed first.
"""

import configparser
import os
import time

from oslo_log import log as logging
import requests
from tempest import clients
from tempest.common import credentials_factory
from tempest import config
from tempest.lib.common.utils import data_utils
from tempest.lib import exceptions as lib_exc

CONF = config.CONF
LOG = logging.getLogger(__name__)

try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

GIB = 1024 ** 3
SHARE_TIMEOUT = 900
SERVER_TIMEOUT = 600
POLL = 3
DEFAULT_NET = 'ps-dhss-vlan344'
DEFAULT_SUBNET = 'ps-dhss-vlan344-subnet'
DEFAULT_SUBNET2 = 'ps-dhss-vlan344-subnet2'
DEFAULT_SUBNET6 = 'ps-dhss-vlan344-subnet-v6'
NAS_SELECT = ('id,name,operational_status,'
              'file_interfaces(ip_address,vlan_id,prefix_length,gateway),'
              'nfs_servers(is_nfsv3_enabled,is_nfsv4_enabled),'
              'smb_servers(netbios_name,is_standalone)')


def get_manila_client(manager):
    for attr in ('shares_v2_client', 'shares_client',
                 'share_v2_client', 'share_client'):
        client = getattr(manager, attr, None)
        if client is not None:
            return client
    from manila_tempest_tests.services.share.v2.json import (
        shares_client as manila_shares_client)
    share_conf = getattr(CONF, 'share', None)
    catalog_type = getattr(share_conf, 'catalog_type', None)
    region = getattr(share_conf, 'region', None) or CONF.identity.region
    endpoint_type = getattr(share_conf, 'endpoint_type', 'public')
    if not catalog_type or catalog_type == 'share':
        try:
            catalog = manager.auth_provider.get_auth()[1].get('catalog', [])
            for entry in catalog:
                if entry.get('type') in ('shared-file-system', 'share'):
                    catalog_type = entry['type']
                    break
        except Exception:
            pass
    return manila_shares_client.SharesV2Client(
        auth_provider=manager.auth_provider,
        service=catalog_type or 'shared-file-system',
        region=region, endpoint_type=endpoint_type)


class PowerStoreDHSSBase(object):
    """Mixin with Manila, Neutron and PowerStore helpers (no tests)."""

    credentials = []
    TEST_SIZE = 3

    # ------------------------------------------------------------------
    # class set-up
    # ------------------------------------------------------------------
    @classmethod
    def skip_checks(cls):
        super(PowerStoreDHSSBase, cls).skip_checks()
        if not CONF.service_available.manila:
            raise cls.skipException("Manila is not available")

    @classmethod
    def setup_clients(cls):
        super(PowerStoreDHSSBase, cls).setup_clients()
        admin_creds = credentials_factory.get_configured_admin_credentials()
        cls.admin_manager = clients.Manager(credentials=admin_creds)
        cls.shares_client = get_manila_client(cls.admin_manager)
        cls.networks_client = cls.admin_manager.networks_client
        cls.subnets_client = cls.admin_manager.subnets_client
        cls._load_powerstore_config()

    @classmethod
    def _load_powerstore_config(cls):
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read('/etc/manila/manila.conf')
        enabled = [b.strip() for b in parser.get(
            'DEFAULT', 'enabled_share_backends', fallback='').split(',')]
        cls.dhss_true_conf = None
        cls.dhss_false_conf = None
        for section in parser.sections():
            if (section not in enabled or not parser.has_option(
                    section, 'emc_share_backend') or
                    parser.get(section, 'emc_share_backend').lower() !=
                    'powerstore'):
                continue
            dhss = parser.getboolean(
                section, 'driver_handles_share_servers', fallback=False)
            conf = {
                'section': section,
                'backend_name': parser.get(
                    section, 'share_backend_name', fallback=section),
                'host': parser.get(section, 'dell_nas_backend_host'),
                'user': parser.get(section, 'dell_nas_login'),
                'password': parser.get(section, 'dell_nas_password'),
                'nas_server': parser.get(
                    section, 'dell_nas_server', fallback=None),
                'limit': parser.getint(
                    section, 'dell_nas_server_limit', fallback=0),
            }
            if dhss and not cls.dhss_true_conf:
                cls.dhss_true_conf = conf
            elif not dhss and not cls.dhss_false_conf:
                cls.dhss_false_conf = conf
        if not cls.dhss_true_conf:
            raise cls.skipException(
                "No enabled DHSS=True PowerStore backend in manila.conf")
        cls.ps = cls.dhss_true_conf

    @classmethod
    def _find_neutron(cls, env_name, net_name=None, subnet_name=None):
        value = os.environ.get(env_name)
        if value:
            return value
        if net_name:
            nets = cls.networks_client.list_networks(
                name=net_name)['networks']
            return nets[0]['id'] if nets else None
        subnets = cls.subnets_client.list_subnets(
            name=subnet_name)['subnets']
        return subnets[0]['id'] if subnets else None

    @classmethod
    def load_neutron_resources(cls):
        cls.neutron_net_id = cls._find_neutron(
            'POWERSTORE_DHSS_NEUTRON_NET_ID', net_name=DEFAULT_NET)
        cls.neutron_subnet_id = cls._find_neutron(
            'POWERSTORE_DHSS_NEUTRON_SUBNET_ID',
            subnet_name=DEFAULT_SUBNET)
        cls.neutron_subnet2_id = cls._find_neutron(
            'POWERSTORE_DHSS_NEUTRON_SUBNET2_ID',
            subnet_name=DEFAULT_SUBNET2)
        cls.neutron_subnet6_id = cls._find_neutron(
            'POWERSTORE_DHSS_NEUTRON_SUBNET6_ID',
            subnet_name=DEFAULT_SUBNET6)
        if not (cls.neutron_net_id and cls.neutron_subnet_id):
            raise cls.skipException(
                "Neutron network %s / subnet %s required (flat or vlan "
                "provider network usable by PowerStore)" %
                (DEFAULT_NET, DEFAULT_SUBNET))
        cls.neutron_subnet = cls.subnets_client.show_subnet(
            cls.neutron_subnet_id)['subnet']
        cls.neutron_network = cls.networks_client.show_network(
            cls.neutron_net_id)['network']

    # ------------------------------------------------------------------
    # PowerStore REST helpers
    # ------------------------------------------------------------------
    @classmethod
    def ps_request(cls, method, path, payload=None, conf=None):
        conf = conf or cls.ps
        kwargs = {'auth': (conf['user'], conf['password']),
                  'verify': False, 'timeout': 60}
        if payload is not None:
            kwargs['json'] = payload
        return requests.request(
            method, 'https://%s/api/rest%s' % (conf['host'], path), **kwargs)

    @classmethod
    def ps_get(cls, path, conf=None):
        resp = cls.ps_request('GET', path, conf=conf)
        if resp.status_code != 200:
            raise AssertionError("PowerStore GET %s -> %s %s" %
                                 (path, resp.status_code, resp.text))
        return resp.json()

    @classmethod
    def ps_nas(cls, name):
        found = cls.ps_get('/nas_server?name=eq.%s&select=%s' %
                           (name, NAS_SELECT))
        return found[0] if found else None

    @classmethod
    def ps_nas_names(cls):
        return {n['name'] for n in cls.ps_get('/nas_server?select=name')}

    @classmethod
    def ps_fs(cls, name):
        found = cls.ps_get(
            '/file_system?name=eq.%s&select=id,name,size_total,'
            'nas_server_id,parent_id' % name)
        return found[0] if found else None

    @classmethod
    def ps_nfs_export(cls, name):
        found = cls.ps_get(
            '/nfs_export?name=eq.%s&select=id,name,file_system_id,'
            'read_only_hosts,read_write_root_hosts,read_write_hosts' % name)
        return found[0] if found else None

    @classmethod
    def ps_smb_share(cls, name):
        found = cls.ps_get(
            '/smb_share?name=eq.%s&select=id,name,file_system_id' % name)
        return found[0] if found else None

    @classmethod
    def ps_delete_nas(cls, nas_id):
        resp = cls.ps_request('DELETE', '/nas_server/%s' % nas_id)
        if resp.status_code not in (204, 404):
            LOG.warning("Cannot delete NAS server %s: %s %s",
                        nas_id, resp.status_code, resp.text)

    # ------------------------------------------------------------------
    # polling
    # ------------------------------------------------------------------
    @staticmethod
    def wait_until(predicate, timeout, desc, interval=POLL):
        end = time.time() + timeout
        last = None
        while time.time() < end:
            last = predicate()
            if last:
                return last
            time.sleep(interval)
        raise AssertionError("Timed out after %ss waiting for %s" %
                             (timeout, desc))

    # ------------------------------------------------------------------
    # share types
    # ------------------------------------------------------------------
    @classmethod
    def create_share_type(cls, dhss, backend_name=None, extra=None):
        specs = {
            'driver_handles_share_servers': str(bool(dhss)),
            'snapshot_support': 'True',
            'create_share_from_snapshot_support': 'True',
            'revert_to_snapshot_support': 'True',
            'share_backend_name': backend_name or cls.ps['backend_name'],
        }
        specs.update(extra or {})
        name = data_utils.rand_name('ps-dhss-type')
        st = cls.shares_client.create_share_type(
            name, extra_specs=specs)['share_type']
        cls.addClassResourceCleanup(cls._delete_share_type, st['id'])
        return st

    @classmethod
    def _delete_share_type(cls, type_id):
        end = time.time() + 300
        while time.time() < end:
            try:
                cls.shares_client.delete_share_type(type_id)
                return
            except lib_exc.NotFound:
                return
            except lib_exc.BadRequest:
                time.sleep(5)
            except Exception as exc:
                LOG.warning("Share type %s delete failed: %s", type_id, exc)
                return

    # ------------------------------------------------------------------
    # share networks
    # ------------------------------------------------------------------
    @classmethod
    def create_share_network(cls, subnet_id=None, net_id=None,
                             extra_subnets=(), register=None):
        sn = cls.shares_client.create_share_network(
            name=data_utils.rand_name('ps-dhss-net'),
            neutron_net_id=net_id or cls.neutron_net_id,
            neutron_subnet_id=subnet_id or cls.neutron_subnet_id
        )['share_network']
        (register or cls.addClassResourceCleanup)(
            cls._cleanup_network, sn['id'])
        for extra in extra_subnets:
            cls.shares_client.create_subnet(
                sn['id'], neutron_net_id=extra.get('net', net_id or
                                                   cls.neutron_net_id),
                neutron_subnet_id=extra['subnet'])
        return sn

    def new_share_network(self, **kwargs):
        return self.create_share_network(register=self.addCleanup, **kwargs)

    @classmethod
    def _cleanup_network(cls, sn_id):
        """Remove everything hanging off a share network, best effort."""
        client = cls.shares_client
        nas_names = set()
        try:
            shares = client.list_shares_with_detail(
                {'share_network_id': sn_id, 'all_tenants': 1})['shares']
        except Exception as exc:
            LOG.warning("Cannot list shares of %s: %s", sn_id, exc)
            shares = []
        end = time.time() + SHARE_TIMEOUT
        while shares and time.time() < end:
            for share in shares:
                try:
                    snaps = client.list_snapshots_with_detail(
                        {'share_id': share['id']})['snapshots']
                except Exception:
                    snaps = []
                for snap in snaps:
                    try:
                        client.force_delete(snap['id'], s_type='snapshots')
                    except Exception:
                        pass
            for share in shares:
                try:
                    client.force_delete(share['id'])
                except lib_exc.NotFound:
                    pass
                except Exception:
                    pass
            time.sleep(8)
            try:
                shares = client.list_shares_with_detail(
                    {'share_network_id': sn_id, 'all_tenants': 1})['shares']
            except Exception:
                shares = []
        if shares:
            LOG.warning("Shares left on network %s: %s", sn_id,
                        [s['id'] for s in shares])
        try:
            servers = client.list_share_servers(
                {'share_network': sn_id})['share_servers']
        except Exception as exc:
            LOG.warning("Cannot list share servers of %s: %s", sn_id, exc)
            servers = []
        for server in servers:
            nas_names.add(server['id'])
            end = time.time() + SERVER_TIMEOUT
            while time.time() < end:
                try:
                    client.delete_share_server(server['id'])
                    break
                except lib_exc.NotFound:
                    break
                except lib_exc.Conflict:
                    time.sleep(8)
                except Exception as exc:
                    LOG.warning("delete server %s: %s", server['id'], exc)
                    break
            try:
                client.wait_for_resource_deletion(server_id=server['id'])
            except Exception as exc:
                LOG.warning("Share server %s not deleted: %s",
                            server['id'], exc)
        try:
            net = client.get_share_network(sn_id)['share_network']
            subnets = net.get('share_network_subnets', [])
            for subnet in subnets[1:]:
                client.delete_subnet(sn_id, subnet['id'])
        except lib_exc.NotFound:
            return
        except Exception as exc:
            LOG.warning("Cannot trim subnets of %s: %s", sn_id, exc)
        end = time.time() + 120
        while time.time() < end:
            try:
                client.delete_share_network(sn_id)
                break
            except lib_exc.NotFound:
                break
            except Exception as exc:
                LOG.info("share network %s delete retry: %s", sn_id, exc)
                time.sleep(5)
        for name in nas_names:
            try:
                nas = cls.ps_nas(name)
                if nas:
                    LOG.warning("Orphan NAS server %s removed", name)
                    cls.ps_delete_nas(nas['id'])
            except Exception as exc:
                LOG.warning("NAS cleanup %s failed: %s", name, exc)

    # ------------------------------------------------------------------
    # shares
    # ------------------------------------------------------------------
    @staticmethod
    def _unwrap(body, key):
        return body.get(key, body)

    def create_share(self, protocol='NFS', network_id=None, size=None,
                     share_type_id=None, snapshot_id=None, wait=True,
                     name=None, **kwargs):
        share = self._unwrap(self.shares_client.create_share(
            share_protocol=protocol,
            size=size or self.TEST_SIZE,
            name=name or data_utils.rand_name('ps-dhss-%s' % protocol.lower()),
            share_type_id=share_type_id or self.share_type['id'],
            share_network_id=network_id,
            snapshot_id=snapshot_id, **kwargs), 'share')
        if wait:
            return self.wait_share(share['id'])
        return share

    def wait_share(self, share_id, status='available'):
        def check():
            share = self._unwrap(self.shares_client.get_share(share_id),
                                 'share')
            if share['status'] == status:
                return share
            if share['status'] in ('error', 'error_deleting') and \
                    status != share['status']:
                raise AssertionError(
                    "Share %s went to %s while waiting for %s" %
                    (share_id, share['status'], status))
            return None
        return self.wait_until(check, SHARE_TIMEOUT,
                               "share %s -> %s" % (share_id, status))

    def wait_share_status_any(self, share_id, statuses):
        def check():
            share = self._unwrap(self.shares_client.get_share(share_id),
                                 'share')
            return share if share['status'] in statuses else None
        return self.wait_until(check, SHARE_TIMEOUT,
                               "share %s in %s" % (share_id, statuses))

    def delete_share(self, share_id):
        self.shares_client.delete_share(share_id)
        self.shares_client.wait_for_resource_deletion(share_id=share_id)

    @classmethod
    def _safe_delete_share(cls, share_id):
        """Force-delete a share (and its snapshots), never raise."""
        try:
            snaps = cls.shares_client.list_snapshots_with_detail(
                {'share_id': share_id})['snapshots']
            for snap in snaps:
                cls.shares_client.force_delete(snap['id'],
                                               s_type='snapshots')
            end = time.time() + 120
            while snaps and time.time() < end:
                time.sleep(2)
                snaps = cls.shares_client.list_snapshots_with_detail(
                    {'share_id': share_id})['snapshots']
            cls.shares_client.force_delete(share_id)
            cls.shares_client.wait_for_resource_deletion(share_id=share_id)
        except lib_exc.NotFound:
            pass
        except Exception as exc:
            LOG.warning("Share %s cleanup failed: %s", share_id, exc)

    def track_share(self, share_id):
        self.addCleanup(self._safe_delete_share, share_id)

    def create_neutron_network(self, cidr, pool, vlan=None, gateway=None,
                               ip_version=4):
        """Create an admin Neutron network/subnet removed on cleanup.

        vlan=None creates a default tenant (geneve) network; otherwise a
        VLAN provider network on the physnet of the primary test network.
        """
        name = data_utils.rand_name('ps-dhss-neutron')
        body = {'name': name, 'shared': True}
        if vlan is not None:
            physnet = self.neutron_network.get('provider:physical_network')
            if not physnet:
                self.skipTest("test network has no physical network")
            body.update({'provider:network_type': 'vlan',
                         'provider:physical_network': physnet,
                         'provider:segmentation_id': vlan})
        net = self.networks_client.create_network(**body)['network']
        self.addCleanup(self._delete_neutron_network, net['id'])
        subnet = self.subnets_client.create_subnet(
            network_id=net['id'], cidr=cidr, ip_version=ip_version,
            gateway_ip=gateway, enable_dhcp=False,
            allocation_pools=[{'start': pool[0], 'end': pool[1]}]
        )['subnet']
        return net, subnet

    @classmethod
    def _delete_neutron_network(cls, net_id):
        end = time.time() + 120
        while time.time() < end:
            try:
                for subnet in cls.subnets_client.list_subnets(
                        network_id=net_id)['subnets']:
                    cls.subnets_client.delete_subnet(subnet['id'])
                cls.networks_client.delete_network(net_id)
                return
            except lib_exc.NotFound:
                return
            except Exception as exc:
                LOG.info("neutron network %s delete retry: %s", net_id, exc)
                time.sleep(5)

    def export_locations(self, share_id):
        body = self.shares_client.list_share_export_locations(share_id)
        return self._unwrap(body, 'export_locations')

    def export_paths(self, share_id):
        return [loc['path'] for loc in self.export_locations(share_id)]

    @staticmethod
    def backend_name_from_path(path):
        if path.startswith('\\\\'):
            return path.split('\\')[-1]
        return path.rsplit(':/', 1)[-1].strip('/')

    @staticmethod
    def ip_from_path(path):
        if path.startswith('\\\\'):
            return path[2:].split('\\')[0]
        return path.rsplit(':/', 1)[0]

    def backend_name(self, share_id):
        return self.backend_name_from_path(self.export_paths(share_id)[0])

    def server_of(self, share):
        server_id = share.get('share_server_id')
        self.assertTrue(server_id, "share has no share_server_id")
        server = self._unwrap(
            self.shares_client.show_share_server(server_id), 'share_server')
        details = self._unwrap(
            self.shares_client.show_share_server_details(server_id),
            'details')
        return server, details

    def nas_of(self, share):
        server, details = self.server_of(share)
        nas = self.ps_nas(server['id'])
        self.assertIsNotNone(
            nas, "NAS server named %s missing on array" % server['id'])
        self.assertEqual(details['nas_server_id'], nas['id'])
        return nas

    # ------------------------------------------------------------------
    # snapshots / access
    # ------------------------------------------------------------------
    def create_snapshot(self, share_id):
        snap = self._unwrap(self.shares_client.create_snapshot(share_id),
                            'snapshot')
        return self.wait_snapshot(snap['id'])

    def wait_snapshot(self, snap_id, status='available'):
        def check():
            snap = self._unwrap(self.shares_client.get_snapshot(snap_id),
                                'snapshot')
            if snap['status'] == status:
                return snap
            if snap['status'] in ('error', 'error_deleting'):
                raise AssertionError("snapshot %s -> %s" %
                                     (snap_id, snap['status']))
            return None
        return self.wait_until(check, SHARE_TIMEOUT,
                               "snapshot %s -> %s" % (snap_id, status))

    def delete_snapshot(self, snap_id):
        self.shares_client.delete_snapshot(snap_id)
        self.shares_client.wait_for_resource_deletion(snapshot_id=snap_id)

    def add_rule(self, share_id, access_type, access_to, level='rw',
                 final=('active', 'error')):
        rule = self._unwrap(self.shares_client.create_access_rule(
            share_id, access_type=access_type, access_to=access_to,
            access_level=level), 'access')
        return self.wait_rule(share_id, rule['id'], final)

    def rules(self, share_id):
        return self._unwrap(self.shares_client.list_access_rules(share_id),
                            'access_list')

    def wait_rule(self, share_id, rule_id, final=('active', 'error')):
        def check():
            for rule in self.rules(share_id):
                if rule['id'] == rule_id and rule['state'] in final:
                    return rule
            return None
        return self.wait_until(check, SHARE_TIMEOUT,
                               "rule %s in %s" % (rule_id, final))

    def delete_rule(self, share_id, rule_id):
        self.shares_client.delete_access_rule(share_id, rule_id)
        self.wait_until(
            lambda: not any(r['id'] == rule_id
                            for r in self.rules(share_id)),
            SHARE_TIMEOUT, "rule %s removal" % rule_id)

    @staticmethod
    def hosts_contain(hosts, address):
        return any(h == address or h.startswith(address + '/')
                   for h in hosts)

    def server_ids_for_network(self, sn_id):
        return {s['id'] for s in self.shares_client.list_share_servers(
            {'share_network': sn_id})['share_servers']}
