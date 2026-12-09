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

"""PowerStore Manila DHSS=True acceptance suite (single test module).

Drives a *live* Manila + PowerStore deployment end to end and verifies every
Manila-visible result against the PowerStore REST API. One module covers:

* the functional scenarios of the ER-59411 test plan (see ``TC_MAP``)
* the additional integration scenarios (extend/shrink, snapshot, revert,
  VLAN handling)
* the security hardening: request timeout, TLS policy, access-rule input
  validation, audit records, missing-NAS-server detection and refusal of
  cross-share-server access changes

``TC_MAP`` maps every test-plan case to the tests that prove it, and
``TestTraceability`` checks offline that the mapping is complete and that
every referenced test exists.

Run only this module::

    stestr run --test-path ... \
        dell_tempest_plugin.tests.powerstore_manila.test_powerstore_dhss_true_acceptance

All Manila resources are removed through ``_cleanup_network`` and every
backend object created directly on the array has its own cleanup. See
the environment variables below.

Environment (all optional, sensible defaults are discovered):

  POWERSTORE_DHSS_NEUTRON_NET_ID      Neutron flat/vlan network for tests
  POWERSTORE_DHSS_NEUTRON_SUBNET_ID   Subnet of that network
  POWERSTORE_DHSS_NEUTRON_SUBNET2_ID  Second IPv4 subnet, same network
  POWERSTORE_DHSS_NEUTRON_SUBNET6_ID  IPv6 subnet, same network

Release under test (all optional, defaults target the DevStack master
deployment):

  POWERSTORE_DHSS_MANILA_CONF         manila.conf of the Manila under test
  POWERSTORE_DHSS_MANILA_SRC          Manila source tree of the Manila under
                                      test (driver VERSION / feature probe)
  POWERSTORE_DHSS_MANILA_PYTHON       python of the Manila under test, used
                                      by the in-process driver harness
  POWERSTORE_DHSS_M_SHR_UNIT          systemd unit of manila-share

Defaults: network ``ps-dhss-vlan344`` with subnets ``ps-dhss-vlan344-subnet``,
``ps-dhss-vlan344-subnet2`` and ``ps-dhss-vlan344-subnet-v6``.
"""

import configparser
import ipaddress
import json
import os
import re
import shutil
import subprocess
import time
import unittest

from oslo_log import log as logging
import requests
from tempest import clients
from tempest.common import credentials_factory
from tempest import config
from tempest.lib.common.utils import data_utils
from tempest.lib import exceptions as lib_exc
from tempest import test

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
MANILA_CONF = os.environ.get('POWERSTORE_DHSS_MANILA_CONF',
                             '/etc/manila/manila.conf')
MANILA_SRC = os.environ.get('POWERSTORE_DHSS_MANILA_SRC', '/opt/stack/manila')
MANILA_PYTHON = os.environ.get('POWERSTORE_DHSS_MANILA_PYTHON',
                               '/opt/stack/data/venv/bin/python')
M_SHR_UNIT = os.environ.get('POWERSTORE_DHSS_M_SHR_UNIT',
                            'devstack@m-shr.service')
PLUGIN_DIR = os.path.join(MANILA_SRC, 'manila', 'share', 'drivers',
                          'dell_emc', 'plugins', 'powerstore')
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
        parser.read(MANILA_CONF)
        enabled = [b.strip() for b in parser.get(
            'DEFAULT', 'enabled_share_backends', fallback='').split(',')]
        cls.dhss_true_conf = None
        cls.dhss_false_conf = None
        cls.dhss_limit_conf = None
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
            if dhss and conf['limit'] and not cls.dhss_limit_conf:
                cls.dhss_limit_conf = conf
            elif dhss and not cls.dhss_true_conf:
                cls.dhss_true_conf = conf
            elif not dhss and not cls.dhss_false_conf:
                cls.dhss_false_conf = conf
        if not cls.dhss_true_conf:
            raise cls.skipException(
                "No enabled DHSS=True PowerStore backend in manila.conf")
        cls.ps = cls.dhss_true_conf

    @staticmethod
    def driver_source():
        with open(os.path.join(PLUGIN_DIR, 'connection.py')) as handle:
            return handle.read()

    @classmethod
    def driver_version(cls):
        """VERSION constant of the PowerStore driver under test."""
        return re.search(r'^VERSION = "([^"]+)"', cls.driver_source(),
                         re.M).group(1)

    @classmethod
    def driver_has(cls, method):
        """True when the driver under test implements ``method``."""
        return bool(re.search(r'^    def %s\(' % method, cls.driver_source(),
                              re.M))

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

    @classmethod
    def ps_nas_exists(cls, name):
        resp = cls.ps_request('GET', '/nas_server?name=eq.%s&select=id' % name)
        return resp.status_code == 200 and bool(resp.json())

    # ------------------------------------------------------------------
    # in-process driver harness (real driver code, real array)
    # ------------------------------------------------------------------
    @classmethod
    def driver_conf(cls, **overrides):
        """Harness configuration of the DHSS=True backend plus overrides."""
        conf = {'host': cls.ps['host'], 'user': cls.ps['user'],
                'password': cls.ps['password'], 'dhss': True}
        conf.update(overrides)
        return conf

    @classmethod
    def run_driver(cls, action, conf=None, **params):
        """Run the driver of the Manila under test against the array.

        Returns the harness response dict (``ok``, ``result``, ``error``).
        """
        request = dict(params, action=action, conf=conf or {
            'host': cls.ps['host'], 'user': cls.ps['user'],
            'password': cls.ps['password'], 'dhss': True})
        env = dict(os.environ, PYTHONPATH=MANILA_SRC)
        proc = subprocess.run(
            [MANILA_PYTHON, '-c', HARNESS_SOURCE], input=json.dumps(request),
            capture_output=True, text=True, env=env, timeout=600)
        marker = '__HARNESS_RESULT__'
        for line in proc.stdout.splitlines():
            if line.startswith(marker):
                return json.loads(line[len(marker):])
        raise AssertionError("driver harness produced no result:\n%s\n%s" %
                             (proc.stdout[-2000:], proc.stderr[-2000:]))

    # ------------------------------------------------------------------
    # fault injection / diagnostics
    # ------------------------------------------------------------------
    @staticmethod
    def _privileged(cmd):
        return cmd if os.geteuid() == 0 else ['sudo', '-n'] + cmd

    def block_array(self, drop=False):
        """Reject (or silently drop) HTTPS traffic to the array."""
        if not shutil.which('iptables'):
            self.skipTest("iptables not available")
        rule = ['OUTPUT', '-p', 'tcp', '-d', self.ps['host'].split(':')[0],
                '--dport', '443', '-j'] + (
            ['DROP'] if drop else ['REJECT', '--reject-with', 'tcp-reset'])
        probe = subprocess.run(self._privileged(['iptables', '-C'] + rule),
                               capture_output=True)
        if probe.returncode not in (0, 1):
            self.skipTest("cannot manage iptables: %s" % probe.stderr)

        def unblock():
            while subprocess.run(
                    self._privileged(['iptables', '-D'] + rule),
                    capture_output=True).returncode == 0:
                pass

        self.addCleanup(unblock)

        def block():
            subprocess.check_call(self._privileged(['iptables', '-I'] + rule))
        return block, unblock

    @staticmethod
    def journal_since(unit, since_epoch):
        """Journal text of ``unit`` since ``since_epoch`` (None if absent)."""
        if not shutil.which('journalctl'):
            return None
        cmd = ['journalctl', '-u', unit, '--since', '@%d' % since_epoch,
               '--no-pager', '-o', 'cat']
        if os.geteuid() != 0:
            cmd = ['sudo', '-n'] + cmd
        proc = subprocess.run(cmd, capture_output=True, text=True)
        return proc.stdout if proc.returncode == 0 else None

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

    def delete_share_server_and_wait(self, server_id):
        """Delete a share server (also one in ``error``) and await removal.

        The manila-tempest-plugin helper treats a server that is still in
        ``error`` right after the asynchronous delete call as undeletable;
        only ``error_deleting`` is a real failure here.
        """
        self.shares_client.delete_share_server(server_id)

        def gone():
            try:
                server = self._unwrap(
                    self.shares_client.show_share_server(server_id),
                    'share_server')
            except lib_exc.NotFound:
                return True
            if server['status'] == 'error_deleting':
                raise AssertionError("share server %s -> error_deleting" %
                                     server_id)
            return False
        self.wait_until(gone, SERVER_TIMEOUT,
                        "share server %s deletion" % server_id)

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

    def instance_id(self, share):
        return re.search(
            r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$',
            self.backend_name(share['id'])).group(0)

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


HARNESS_SOURCE = r'''# Copyright 2026 Dell Inc.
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

"""In-process driver harness for the PowerStore DHSS=True suites.

Manila never hands the driver a share network whose allocated IP lies outside
its CIDR, so the pre-flight rejection paths cannot be provoked through the
Manila API.  This script runs the *real* ``PowerStoreStorageConnection``
code of the Manila under test, against the *real* PowerStore array, and
reports the outcome as JSON.  It is executed with the python interpreter of
the Manila under test (``POWERSTORE_DHSS_MANILA_PYTHON``) so the exact release
code (master, Epoxy, Caracal ...) is exercised.

Usage::

    python powerstore_driver_harness.py < request.json > response.json

Request::

    {"action": "setup" | "teardown" | "validate" | "connect" | "stats" |
               "update_access" | "ensure_share" | "pools",
     "conf": {"host": ..., "user": ..., "password": ..., "dhss": true,
              "verify": false, "non_production": true, "timeout": null},
     "network_info": {...},            # setup / validate
     "server_details": {...},          # teardown
     "share": {...}, "share_server": {...},
     "rules": [...], "add_rules": [...], "delete_rules": [...]}

Response: ``{"ok": bool, "result": ..., "error": {"type", "message"},
"logs": [formatted log records of the driver run]}``.
"""

import json
import logging
import sys
import tempfile

LOG_RECORDS = []


class _Collector(logging.Handler):
    def emit(self, record):
        try:
            LOG_RECORDS.append(record.getMessage())
        except Exception:
            pass


def _bootstrap():
    from oslo_config import cfg

    from manila import coordination
    from manila import exception  # noqa: F401  (registers options)

    lock_dir = tempfile.mkdtemp(prefix='ps-harness-locks-')
    cfg.CONF.import_opt('lock_path', 'oslo_concurrency.lockutils',
                        group='oslo_concurrency')
    cfg.CONF.set_override('lock_path', lock_dir, group='oslo_concurrency')
    cfg.CONF.set_override('backend_url', 'file://%s' % lock_dir,
                          group='coordination')
    coordination.LOCK_COORDINATOR.start()


class _Conf(object):
    def __init__(self, values):
        self.values = values

    def safe_get(self, name):
        return self.values.get(name)

    def append_config_values(self, *args, **kwargs):
        pass


class _Driver(object):
    def __init__(self, conf):
        self.configuration = conf


def _build(conf):
    from manila.share.drivers.dell_emc.plugins.powerstore import connection

    values = {
        'dell_nas_backend_host': conf['host'],
        'dell_nas_login': conf['user'],
        'dell_nas_password': conf['password'],
        'dell_ssl_cert_verify': conf.get('verify', False),
        'dell_non_production_mode': conf.get('non_production', True),
        'dell_nas_request_timeout': conf.get('timeout'),
        'driver_handles_share_servers': conf.get('dhss', True),
        'dell_nas_server': conf.get('nas_server'),
        'dell_nas_server_limit': conf.get('limit', 0),
    }
    plugin = connection.PowerStoreStorageConnection(
        configuration=_Conf(values))
    plugin.connect(_Driver(_Conf(values)), None)
    return plugin


def _run(request):
    _bootstrap()
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(_Collector())
    action = request['action']
    plugin = _build(request['conf'])
    if action == 'connect':
        return {'dhss': plugin.driver_handles_share_servers,
                'degraded': getattr(plugin, 'tls_degraded', None)}
    if action == 'stats':
        stats = {}
        plugin.update_share_stats(stats)
        return stats
    if action == 'update_access':
        return plugin.update_access(
            None, request['share'], request['rules'],
            request.get('add_rules'), request.get('delete_rules'),
            request.get('share_server'))
    if action == 'ensure_share':
        plugin.ensure_share(None, request['share'], request['share_server'])
        return {}
    if action == 'pools':
        return plugin.get_share_server_pools(request['share_server'])
    if action == 'setup':
        return plugin.setup_server(request['network_info'])
    if action == 'teardown':
        plugin.teardown_server(request['server_details'])
        return {}
    if action == 'validate':
        info = request['network_info']
        plugin._validate_network_info(info, info['network_allocations'][0])
        return {}
    raise ValueError('unknown action %s' % action)


def main():
    request = json.load(sys.stdin)
    response = {'ok': True, 'result': None, 'error': None, 'logs': []}
    try:
        response['result'] = _run(request)
    except BaseException as exc:
        response['ok'] = False
        response['error'] = {
            'type': '%s.%s' % (type(exc).__module__, type(exc).__name__),
            'message': str(exc)}
    response['logs'] = LOG_RECORDS
    sys.stdout.write('\n__HARNESS_RESULT__' + json.dumps(response) + '\n')


if __name__ == '__main__':
    main()
'''


class _DHSSEdgeBase(PowerStoreDHSSBase,
                    test.BaseTestCase):
    """Base for edge-case classes: loads Neutron data + DHSS=True type."""

    __test__ = False

    @classmethod
    def resource_setup(cls):
        super(_DHSSEdgeBase, cls).resource_setup()
        cls.load_neutron_resources()
        cls.share_type = cls.create_share_type(True)

    def servers_for(self, network_id):
        return self.shares_client.list_share_servers(
            {'share_network': network_id})['share_servers']

    def wait_server_status(self, network_id, status):
        def check():
            servers = self.servers_for(network_id)
            return servers if servers and all(
                s['status'] == status for s in servers) else None
        return self.wait_until(check, 600,
                               "share server -> %s" % status)

    def create_backend_nfs(self, nas, size_gb=3):
        """Create FS + NFS export directly on the array; auto-cleaned."""
        name = data_utils.rand_name('zz-ps-dhss-mgd')
        resp = self.ps_request('POST', '/file_system', {
            'name': name, 'size_total': size_gb * GIB,
            'nas_server_id': nas['id']})
        self.assertEqual(201, resp.status_code, resp.text)
        fs_id = resp.json()['id']
        self.addCleanup(self.ps_request, 'DELETE', '/file_system/%s' % fs_id)
        resp = self.ps_request('POST', '/nfs_export', {
            'file_system_id': fs_id, 'path': '/' + name, 'name': name})
        self.assertEqual(201, resp.status_code, resp.text)
        return name, fs_id

    def create_backend_cifs(self, nas, size_gb=3):
        name = data_utils.rand_name('zz-ps-dhss-mgd')
        resp = self.ps_request('POST', '/file_system', {
            'name': name, 'size_total': size_gb * GIB,
            'nas_server_id': nas['id']})
        self.assertEqual(201, resp.status_code, resp.text)
        fs_id = resp.json()['id']
        self.addCleanup(self.ps_request, 'DELETE', '/file_system/%s' % fs_id)
        resp = self.ps_request('POST', '/smb_share', {
            'file_system_id': fs_id, 'path': '/' + name, 'name': name})
        self.assertEqual(201, resp.status_code, resp.text)
        return name, fs_id


# ----------------------------------------------------------------------
# Isolation and concurrency
# ----------------------------------------------------------------------
class TestPowerStoreDHSSIsolation(_DHSSEdgeBase):
    __test__ = True

    def test_two_share_networks_get_independent_nas_servers(self):
        sn_a = self.new_share_network()
        sn_b = self.new_share_network()
        share_a = self.create_share('NFS', sn_a['id'])
        share_b = self.create_share('NFS', sn_b['id'])
        self.assertNotEqual(share_a['share_server_id'],
                            share_b['share_server_id'])
        nas_a = self.nas_of(share_a)
        nas_b = self.nas_of(share_b)
        self.assertNotEqual(nas_a['id'], nas_b['id'])
        ip_a = nas_a['file_interfaces'][0]['ip_address']
        ip_b = nas_b['file_interfaces'][0]['ip_address']
        self.assertNotEqual(ip_a, ip_b)
        name_a = self.backend_name(share_a['id'])
        name_b = self.backend_name(share_b['id'])
        on_a = {f['name'] for f in self.ps_get(
            '/file_system?nas_server_id=eq.%s&select=name' % nas_a['id'])}
        on_b = {f['name'] for f in self.ps_get(
            '/file_system?nas_server_id=eq.%s&select=name' % nas_b['id'])}
        self.assertIn(name_a, on_a)
        self.assertNotIn(name_b, on_a)
        self.assertIn(name_b, on_b)
        self.assertNotIn(name_a, on_b)
        self.assertEqual(ip_a, self.ip_from_path(
            self.export_paths(share_a['id'])[0]))
        self.assertEqual(ip_b, self.ip_from_path(
            self.export_paths(share_b['id'])[0]))

    def test_access_rule_on_one_network_does_not_touch_the_other(self):
        sn_a = self.new_share_network()
        sn_b = self.new_share_network()
        share_a = self.create_share('NFS', sn_a['id'])
        share_b = self.create_share('NFS', sn_b['id'])
        rule = self.add_rule(share_a['id'], 'ip', '192.0.2.77', 'rw')
        self.assertEqual('active', rule['state'])
        export_a = self.ps_nfs_export(self.backend_name(share_a['id']))
        export_b = self.ps_nfs_export(self.backend_name(share_b['id']))
        self.assertTrue(self.hosts_contain(
            export_a['read_write_root_hosts'], '192.0.2.77'))
        self.assertEqual([], export_b['read_write_root_hosts'])
        self.assertEqual([], self.rules(share_b['id']))

    def test_deleting_one_network_server_leaves_the_other_intact(self):
        sn_a = self.new_share_network()
        sn_b = self.new_share_network()
        share_a = self.create_share('NFS', sn_a['id'])
        share_b = self.create_share('NFS', sn_b['id'])
        server_a = share_a['share_server_id']
        nas_b = self.nas_of(share_b)
        self.delete_share(share_a['id'])
        self.shares_client.delete_share_server(server_a)
        self.shares_client.wait_for_resource_deletion(server_id=server_a)
        self.assertIsNone(self.ps_nas(server_a))
        self.assertEqual(nas_b['id'], self.nas_of(share_b)['id'])
        self.assertIsNotNone(self.ps_fs(self.backend_name(share_b['id'])))

    def test_parallel_shares_on_new_network_create_one_nas_server(self):
        before = self.ps_nas_names()
        sn = self.new_share_network()
        shares = [self.create_share('NFS' if i % 2 else 'CIFS', sn['id'],
                                    wait=False) for i in range(4)]
        shares = [self.wait_share(s['id']) for s in shares]
        servers = {s['share_server_id'] for s in shares}
        self.assertEqual(1, len(servers), servers)
        self.assertEqual(1, len(self.servers_for(sn['id'])))
        created = self.ps_nas_names() - before
        self.assertEqual(servers, created)

    def test_parallel_new_networks_create_separate_servers(self):
        before = self.ps_nas_names()
        networks = [self.new_share_network() for _ in range(2)]
        shares = [self.create_share('NFS', sn['id'], wait=False)
                  for sn in networks]
        shares = [self.wait_share(s['id']) for s in shares]
        servers = {s['share_server_id'] for s in shares}
        self.assertEqual(2, len(servers))
        self.assertEqual(servers, self.ps_nas_names() - before)
        ips = {self.ip_from_path(self.export_paths(s['id'])[0])
               for s in shares}
        self.assertEqual(2, len(ips))


# ----------------------------------------------------------------------
# Share server lifecycle
# ----------------------------------------------------------------------
class TestPowerStoreDHSSLifecycle(_DHSSEdgeBase):
    __test__ = True

    def test_server_teardown_removes_nas_and_allows_network_delete(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        server_id = share['share_server_id']
        nas = self.nas_of(share)
        self.delete_share(share['id'])
        self.shares_client.delete_share_server(server_id)
        self.shares_client.wait_for_resource_deletion(server_id=server_id)
        self.wait_until(lambda: self.ps_nas(server_id) is None, 120,
                        "NAS server %s removal" % server_id)
        self.assertNotIn(nas['id'], [n['id'] for n in
                                     self.ps_get('/nas_server?select=id')])
        self.shares_client.delete_share_network(sn['id'])
        self.shares_client.wait_for_resource_deletion(sn_id=sn['id'])

    def test_share_network_recreates_new_server_after_teardown(self):
        sn = self.new_share_network()
        first = self.create_share('NFS', sn['id'])
        old_server = first['share_server_id']
        old_nas = self.nas_of(first)
        self.delete_share(first['id'])
        self.shares_client.delete_share_server(old_server)
        self.shares_client.wait_for_resource_deletion(server_id=old_server)
        second = self.create_share('NFS', sn['id'])
        self.assertNotEqual(old_server, second['share_server_id'])
        new_nas = self.nas_of(second)
        self.assertNotEqual(old_nas['id'], new_nas['id'])
        self.assertIsNone(self.ps_nas(old_server))

    def test_share_network_delete_blocked_while_server_exists(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        self.assertRaises(lib_exc.Conflict,
                          self.shares_client.delete_share_network, sn['id'])
        self.assertIsNotNone(self.nas_of(share))

    def test_share_server_delete_with_share_is_refused_and_nas_kept(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        self.assertRaises(lib_exc.Conflict,
                          self.shares_client.delete_share_server,
                          share['share_server_id'])
        self.assertIsNotNone(self.nas_of(share))
        self.assertIsNotNone(self.ps_fs(self.backend_name(share['id'])))

    def test_teardown_is_idempotent_when_nas_removed_out_of_band(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        server_id = share['share_server_id']
        nas = self.nas_of(share)
        self.delete_share(share['id'])
        self.ps_delete_nas(nas['id'])
        self.assertIsNone(self.ps_nas(server_id))
        self.shares_client.delete_share_server(server_id)
        self.shares_client.wait_for_resource_deletion(server_id=server_id)

    def test_share_server_listed_with_network_and_active_status(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        servers = self.servers_for(sn['id'])
        self.assertEqual([share['share_server_id']],
                         [s['id'] for s in servers])
        self.assertEqual('active', servers[0]['status'])


# ----------------------------------------------------------------------
# Network validation / rollback
# ----------------------------------------------------------------------
class TestPowerStoreDHSSNetworkValidation(_DHSSEdgeBase):
    __test__ = True

    def _assert_failed_server_left_nothing(self, share_id, sn_id, before):
        share = self.wait_share_status_any(share_id, ('error',))
        self.assertEqual('error', share['status'])
        self.wait_server_status(sn_id, 'error')
        self.assertEqual(before, self.ps_nas_names())

    def test_unsupported_geneve_network_is_rejected_without_nas(self):
        net, subnet = self.create_neutron_network(
            '10.250.77.0/28', ('10.250.77.2', '10.250.77.10'))
        sn = self.new_share_network(subnet_id=subnet['id'], net_id=net['id'])
        before = self.ps_nas_names()
        share = self.create_share('NFS', sn['id'], wait=False)
        self._assert_failed_server_left_nothing(share['id'], sn['id'],
                                                before)

    def test_ip_conflict_rolls_back_created_nas_server(self):
        if self.neutron_network.get('provider:network_type') != 'vlan':
            self.skipTest("requires a vlan provider network")
        net, subnet = self.create_neutron_network(
            '10.247.105.0/24', ('10.247.105.50', '10.247.105.50'),
            vlan=347, gateway='10.247.105.1')
        holder = self.ps_request('POST', '/nas_server', {
            'name': data_utils.rand_name('zz-ps-dhss-holder')})
        self.assertEqual(201, holder.status_code, holder.text)
        holder_id = holder.json()['id']
        self.addCleanup(self.ps_delete_nas, holder_id)
        resp = self.ps_request('POST', '/file_interface', {
            'nas_server_id': holder_id, 'ip_address': '10.247.105.50',
            'prefix_length': 24, 'vlan_id': 347,
            'gateway': '10.247.105.1'})
        self.assertEqual(201, resp.status_code, resp.text)
        sn = self.new_share_network(subnet_id=subnet['id'], net_id=net['id'])
        before = self.ps_nas_names()
        share = self.create_share('NFS', sn['id'], wait=False)
        started = int(time.time()) - 30
        self._assert_failed_server_left_nothing(share['id'], sn['id'],
                                                before)
        log = self.journal_since(M_SHR_UNIT, started)
        if log is not None:
            self.assertIn('event=file_interface_refused', log)
        self.assertIn(holder.json()['id'],
                      [n['id'] for n in self.ps_get('/nas_server?select=id')])

    def test_subnets_on_different_segments_are_rejected_without_nas(self):
        if self.neutron_network.get('provider:network_type') != 'vlan':
            self.skipTest("requires a vlan provider network")
        net2, subnet2 = self.create_neutron_network(
            '10.247.106.0/24', ('10.247.106.200', '10.247.106.220'),
            vlan=348, gateway='10.247.106.1')
        sn = self.new_share_network(
            extra_subnets=[{'subnet': subnet2['id'], 'net': net2['id']}])
        before = self.ps_nas_names()
        share = self.create_share('NFS', sn['id'], wait=False)
        self._assert_failed_server_left_nothing(share['id'], sn['id'],
                                                before)

    def test_multiple_subnets_on_same_segment_get_one_interface_each(self):
        if not self.neutron_subnet2_id:
            self.skipTest("second IPv4 subnet not available")
        sn = self.new_share_network(
            extra_subnets=[{'subnet': self.neutron_subnet2_id}])
        share = self.create_share('NFS', sn['id'])
        nas = self.nas_of(share)
        ifaces = nas['file_interfaces']
        self.assertEqual(2, len(ifaces), ifaces)
        subnet2 = self.subnets_client.show_subnet(
            self.neutron_subnet2_id)['subnet']
        cidrs = [ipaddress.ip_network(self.neutron_subnet['cidr']),
                 ipaddress.ip_network(subnet2['cidr'])]
        for cidr in cidrs:
            self.assertEqual(1, sum(
                ipaddress.ip_address(i['ip_address']) in cidr
                for i in ifaces))
        locations = self.export_locations(share['id'])
        self.assertEqual({i['ip_address'] for i in ifaces},
                         {self.ip_from_path(loc['path']) for loc in locations})
        self.assertTrue(any(loc['preferred'] for loc in locations))
        rule = self.add_rule(share['id'], 'ip', '192.0.2.50', 'rw')
        self.assertEqual('active', rule['state'])
        cifs = self.create_share('CIFS', sn['id'])
        self.assertEqual(2, len(self.export_paths(cifs['id'])))
        self.assertEqual(share['share_server_id'], cifs['share_server_id'])

    def test_ipv6_subnet_is_supported(self):
        if not self.neutron_subnet6_id:
            self.skipTest("IPv6 subnet not available")
        sn = self.new_share_network(subnet_id=self.neutron_subnet6_id)
        share = self.create_share('NFS', sn['id'])
        nas = self.nas_of(share)
        iface = nas['file_interfaces'][0]
        self.assertEqual(6, ipaddress.ip_address(iface['ip_address']).version)
        self.assertEqual(64, iface['prefix_length'])
        path = self.export_paths(share['id'])[0]
        self.assertIn(':/', path)
        self.assertTrue(path.startswith(iface['ip_address']))
        fs = self.ps_fs(self.backend_name(share['id']))
        self.assertEqual(nas['id'], fs['nas_server_id'])
        rule = self.add_rule(share['id'], 'ip', '2001:db8:1::5', 'rw')
        self.assertEqual('active', rule['state'])


# ----------------------------------------------------------------------
# DHSS=False backward compatibility
# ----------------------------------------------------------------------
class TestPowerStoreDHSSFalseCompat(_DHSSEdgeBase):
    __test__ = True

    @classmethod
    def skip_checks(cls):
        super(TestPowerStoreDHSSFalseCompat, cls).skip_checks()

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSFalseCompat, cls).resource_setup()
        if not cls.dhss_false_conf:
            raise cls.skipException(
                "No enabled DHSS=False PowerStore backend in manila.conf")
        cls.false_conf = cls.dhss_false_conf
        cls.false_type = cls.create_share_type(
            False, backend_name=cls.false_conf['backend_name'])
        cls.static_nas = cls.ps_nas(cls.false_conf['nas_server'])
        if not cls.static_nas:
            raise cls.skipException("Configured static NAS server missing")

    def create_static_share(self, protocol='NFS', **kwargs):
        share = self.create_share(
            protocol, None, share_type_id=self.false_type['id'], wait=False,
            **kwargs)
        self.track_share(share['id'])
        return self.wait_share(share['id'])

    def test_dhss_false_nfs_share_uses_configured_nas_server(self):
        before = self.ps_nas_names()
        share = self.create_static_share('NFS')
        self.assertFalse(share.get('share_server_id'))
        name = self.backend_name(share['id'])
        fs = self.ps_fs(name)
        self.assertEqual(self.static_nas['id'], fs['nas_server_id'])
        self.assertEqual(
            self.static_nas['file_interfaces'][0]['ip_address'],
            self.ip_from_path(self.export_paths(share['id'])[0]))
        self.assertEqual(before, self.ps_nas_names())
        self.delete_share(share['id'])
        self.wait_until(lambda: self.ps_fs(name) is None, 120,
                        "filesystem removal")
        self.assertIsNotNone(self.ps_nas(self.false_conf['nas_server']))

    def test_dhss_false_cifs_share_uses_configured_nas_server(self):
        share = self.create_static_share('CIFS')
        self.assertFalse(share.get('share_server_id'))
        name = self.backend_name(share['id'])
        fs = self.ps_fs(name)
        self.assertEqual(self.static_nas['id'], fs['nas_server_id'])
        self.assertIsNotNone(self.ps_smb_share(name))

    def test_dhss_false_access_snapshot_extend_revert(self):
        share = self.create_static_share('NFS')
        name = self.backend_name(share['id'])
        rule = self.add_rule(share['id'], 'ip', '192.0.2.88', 'rw')
        self.assertEqual('active', rule['state'])
        self.assertTrue(self.hosts_contain(
            self.ps_nfs_export(name)['read_write_root_hosts'], '192.0.2.88'))
        snap = self.create_snapshot(share['id'])
        self.shares_client.revert_to_snapshot(share['id'], snap['id'])
        self.wait_share(share['id'])
        self.shares_client.extend_share(share['id'], share['size'] + 1)
        share = self.wait_share(share['id'])
        self.assertEqual((share['size']) * GIB,
                         self.ps_fs(name)['size_total'])

    def test_dhss_false_share_type_with_share_network_ends_in_error(self):
        before = self.ps_nas_names()
        sn = self.new_share_network()
        share = self.create_share(
            'NFS', sn['id'], share_type_id=self.false_type['id'],
            wait=False)
        self.track_share(share['id'])
        share = self.wait_share_status_any(share['id'], ('error',))
        self.assertFalse(share.get('share_server_id'))
        self.assertEqual([], self.servers_for(sn['id']))
        self.assertEqual(before, self.ps_nas_names())

    def test_dhss_false_backend_reports_static_server_capabilities(self):
        pools = self.shares_client.list_pools(detail=True)['pools']
        mine = [p for p in pools if p['name'].split('@')[1].split('#')[0] ==
                self.false_conf['section']]
        self.assertEqual(1, len(mine))
        self.assertEqual(self.driver_version(),
                         mine[0]['capabilities']['driver_version'])


# ----------------------------------------------------------------------
# Manage / unmanage on a DHSS=True share server
# ----------------------------------------------------------------------
class TestPowerStoreDHSSManage(_DHSSEdgeBase):
    __test__ = True

    @classmethod
    def skip_checks(cls):
        super(TestPowerStoreDHSSManage, cls).skip_checks()
        if not (cls.driver_has('manage_existing') and
                cls.driver_has('manage_existing_snapshot')):
            raise cls.skipException(
                "PowerStore driver %s has no manage/unmanage support" %
                cls.driver_version())

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSManage, cls).resource_setup()
        cls.network = cls.create_share_network()
        cls._seed_share = None

    def seed(self):
        cls = type(self)
        if cls._seed_share is None:
            cls._seed_share = self.create_share('NFS', self.network['id'])
        return cls._seed_share

    def _manage(self, protocol, name, nas, expect='available'):
        seed = self.seed()
        ip = nas['file_interfaces'][0]['ip_address']
        path = ('%s:/%s' % (ip, name) if protocol == 'NFS'
                else '\\\\%s\\%s' % (ip, name))
        managed = self._unwrap(self.shares_client.manage_share(
            service_host=seed['host'], protocol=protocol, export_path=path,
            share_type_id=self.share_type['id'],
            share_server_id=seed['share_server_id'],
            name=data_utils.rand_name('ps-dhss-managed')), 'share')
        self.track_share(managed['id'])
        if expect == 'available':
            return self.wait_share(managed['id'])
        return self.wait_share_status_any(managed['id'], (expect,))

    def test_manage_nfs_share_into_share_server(self):
        nas = self.nas_of(self.seed())
        name, fs_id = self.create_backend_nfs(nas, 3)
        managed = self._manage('NFS', name, nas)
        self.assertEqual(3, managed['size'])
        self.assertEqual(self.seed()['share_server_id'],
                         managed['share_server_id'])
        self.assertEqual(
            nas['file_interfaces'][0]['ip_address'],
            self.ip_from_path(self.export_paths(managed['id'])[0]))
        self.assertEqual(name, self.backend_name(managed['id']))

    def test_manage_cifs_share_into_share_server(self):
        nas = self.nas_of(self.seed())
        name, fs_id = self.create_backend_cifs(nas, 3)
        managed = self._manage('CIFS', name, nas)
        self.assertEqual(3, managed['size'])
        self.assertEqual(name, self.backend_name(managed['id']))

    def test_unmanage_share_preserves_backend_filesystem(self):
        nas = self.nas_of(self.seed())
        name, fs_id = self.create_backend_nfs(nas, 3)
        managed = self._manage('NFS', name, nas)
        self.shares_client.unmanage_share(managed['id'])
        self.shares_client.wait_for_resource_deletion(share_id=managed['id'])
        self.assertIsNotNone(self.ps_fs(name))
        self.assertIsNotNone(self.ps_nfs_export(name))
        again = self._manage('NFS', name, nas)
        self.assertEqual(3, again['size'])

    def test_manage_nonexistent_export_ends_in_manage_error(self):
        nas = self.nas_of(self.seed())
        managed = self._manage('NFS', data_utils.rand_name('zz-nope'), nas,
                               expect='manage_error')
        self.assertEqual('manage_error', managed['status'])

    def test_unmanage_and_manage_snapshot_on_share_server_share(self):
        share = self.create_share('NFS', self.network['id'])
        fs = self.ps_fs(self.backend_name(share['id']))
        snap = self.create_snapshot(share['id'])
        children = self.ps_get('/file_system?parent_id=eq.%s&select=name'
                               % fs['id'])
        self.assertEqual(1, len(children))
        provider_location = children[0]['name']
        self.shares_client.unmanage_snapshot(snap['id'])
        self.shares_client.wait_for_resource_deletion(snapshot_id=snap['id'])
        self.assertEqual(1, len(self.ps_get(
            '/file_system?parent_id=eq.%s&select=name' % fs['id'])))
        managed = self._unwrap(self.shares_client.manage_snapshot(
            share['id'], provider_location), 'snapshot')
        managed = self.wait_snapshot(managed['id'])
        self.assertEqual('available', managed['status'])
        self.delete_snapshot(managed['id'])


# ----------------------------------------------------------------------
# Service restart persistence
# ----------------------------------------------------------------------
class TestPowerStoreDHSSServiceRestart(_DHSSEdgeBase):
    __test__ = True

    SERVICE = M_SHR_UNIT

    @classmethod
    def skip_checks(cls):
        super(TestPowerStoreDHSSServiceRestart, cls).skip_checks()
        if not shutil.which('systemctl'):
            raise cls.skipException("systemctl not available")

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSServiceRestart, cls).resource_setup()
        cls.network = cls.create_share_network()

    def _restart(self):
        subprocess.check_call(['sudo', '-n', 'systemctl', 'restart',
                               self.SERVICE])
        time.sleep(30)
        self.wait_until(self._backend_reports_pool, 180,
                        "backend capabilities after restart", interval=5)

    def _backend_reports_pool(self):
        pools = self.shares_client.list_pools(detail=True).get('pools', [])
        return any('powerstore_dhss_true' in p.get('name', '')
                   for p in pools)

    def test_share_server_state_survives_manila_share_restart(self):
        share = self.create_share('NFS', self.network['id'])
        rule = self.add_rule(share['id'], 'ip', '192.0.2.66', 'rw')
        self.assertEqual('active', rule['state'])
        nas = self.nas_of(share)
        names_before = self.ps_nas_names()
        self._restart()
        after = self._unwrap(self.shares_client.get_share(share['id']),
                             'share')
        self.assertEqual('available', after['status'])
        self.assertEqual(nas['id'], self.nas_of(after)['id'])
        new_rule = self.add_rule(share['id'], 'ip', '192.0.2.67', 'rw')
        self.assertEqual('active', new_rule['state'])
        export = self.ps_nfs_export(self.backend_name(share['id']))
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.66'))
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.67'))
        second = self.create_share('NFS', self.network['id'])
        self.assertEqual(share['share_server_id'], second['share_server_id'])
        self.assertEqual(names_before, self.ps_nas_names())
        snap = self.create_snapshot(second['id'])
        self.delete_snapshot(snap['id'])


# ----------------------------------------------------------------------
# NAS server limit (requires a DHSS=True backend with dell_nas_server_limit)
# ----------------------------------------------------------------------
class TestPowerStoreDHSSNasServerLimit(_DHSSEdgeBase):
    """The limit backend must have ``dell_nas_server_limit`` equal to the
    number of NAS servers already present on the (otherwise idle) array.
    """
    __test__ = True

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSNasServerLimit, cls).resource_setup()
        if not cls.dhss_limit_conf:
            raise cls.skipException(
                "No DHSS=True backend with dell_nas_server_limit enabled")
        cls.limit_conf = cls.dhss_limit_conf
        cls.limit_type = cls.create_share_type(
            True, backend_name=cls.limit_conf['backend_name'])

    def test_nas_server_limit_blocks_new_share_server(self):
        limit = self.limit_conf['limit']
        current = len(self.ps_nas_names())
        if current < limit:
            self.skipTest("array has %d NAS servers, limit is %d; set the "
                          "limit equal to the current count" %
                          (current, limit))
        before = self.ps_nas_names()
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'],
                                  share_type_id=self.limit_type['id'],
                                  wait=False)
        self.track_share(share['id'])
        self.wait_share_status_any(share['id'], ('error',))
        self.wait_server_status(sn['id'], 'error')
        self.assertEqual(before, self.ps_nas_names())


# ----------------------------------------------------------------------
# Driver pre-flight validation (real driver code, real array)
# ----------------------------------------------------------------------
class TestPowerStoreDHSSPreflight(_DHSSEdgeBase):
    """tc_network_validation_001..003, tc_vlan_validation_001, init_002.

    Manila only ever hands the driver consistent allocations, so the
    rejection paths are driven through the in-process harness which runs the
    driver of the Manila under test against the live array.
    """
    __test__ = True

    CIDR = '192.168.1.0/24'

    def network_info(self, ip='192.168.1.10', gateway='192.168.1.1',
                     cidr=None, network_type='flat', segmentation_id=None):
        server_id = data_utils.rand_name('zz-ps-dhss-pre').lower()
        self.addCleanup(self._remove_nas_named, server_id)
        cidr = cidr or self.CIDR
        return {
            'server_id': server_id,
            'share_network_id': data_utils.rand_uuid(),
            'segmentation_id': segmentation_id,
            'network_type': network_type,
            'cidr': cidr,
            'security_services': [],
            'network_allocations': [{
                'ip_address': ip, 'gateway': gateway, 'cidr': cidr,
                'network_type': network_type,
                'segmentation_id': segmentation_id, 'mtu': 1500}],
        }

    @classmethod
    def _remove_nas_named(cls, name):
        nas = cls.ps_nas(name)
        if nas:
            cls.ps_delete_nas(nas['id'])

    def assert_rejected_without_array_change(self, info, message, kind):
        before = self.ps_nas_names()
        out = self.run_driver('setup', network_info=info)
        self.assertFalse(out['ok'], out)
        self.assertIn(kind, out['error']['type'])
        self.assertIn(message, out['error']['message'])
        self.assertIsNone(self.ps_nas(info['server_id']))
        self.assertEqual(before, self.ps_nas_names())
        self.assertTrue(
            any('event=share_server_network_rejected' in line
                for line in out['logs']), out['logs'])

    def test_valid_ip_and_gateway_within_cidr_pass_validation(self):
        info = self.network_info()
        out = self.run_driver('validate', network_info=info)
        self.assertTrue(out['ok'], out)

    def test_ip_outside_cidr_is_rejected_before_any_array_call(self):
        info = self.network_info(ip='192.168.2.10')
        self.assert_rejected_without_array_change(
            info, "Allocated IP 192.168.2.10 is outside subnet CIDR "
            "192.168.1.0/24", 'NetworkBadConfigurationException')

    def test_gateway_outside_cidr_is_rejected_before_any_array_call(self):
        info = self.network_info(gateway='192.168.2.1')
        self.assert_rejected_without_array_change(
            info, "Gateway 192.168.2.1 is outside subnet CIDR "
            "192.168.1.0/24", 'NetworkBadConfigurationException')

    def test_vlan_id_out_of_range_is_rejected_before_any_array_call(self):
        info = self.network_info(network_type='vlan', segmentation_id=5000)
        self.assert_rejected_without_array_change(
            info, "range 1-4094", 'NetworkBadConfigurationException')

    def test_vxlan_segmentation_id_is_not_used_as_vlan_id(self):
        info = self.network_info(network_type='vxlan',
                                 segmentation_id=51634)
        self.assert_rejected_without_array_change(
            info, "vxlan", 'NetworkBadConfigurationException')

    def test_flat_network_creates_untagged_interface_on_array(self):
        info = self.network_info(ip='10.250.88.5', gateway='10.250.88.1',
                                 cidr='10.250.88.0/24',
                                 network_type='flat',
                                 segmentation_id=51634)
        out = self.run_driver('setup', network_info=info)
        self.assertTrue(out['ok'], out)
        details = out['result']
        nas = self.ps_nas(info['server_id'])
        self.assertIsNotNone(nas)
        self.assertEqual(details['nas_server_id'], nas['id'])
        iface = nas['file_interfaces'][0]
        self.assertEqual('10.250.88.5', iface['ip_address'])
        self.assertEqual(24, iface['prefix_length'])
        self.assertEqual('10.250.88.1', iface['gateway'])
        self.assertFalse(iface['vlan_id'])
        self.assertEqual(1, len(nas['nfs_servers']))
        self.assertEqual(1, len(nas['smb_servers']))
        out = self.run_driver('teardown', server_details=details)
        self.assertTrue(out['ok'], out)
        self.assertIsNone(self.ps_nas(info['server_id']))

    def test_vlan_network_creates_tagged_interface_on_array(self):
        info = self.network_info(ip='10.250.89.5', gateway='10.250.89.1',
                                 cidr='10.250.89.0/24',
                                 network_type='vlan', segmentation_id=1234)
        out = self.run_driver('setup', network_info=info)
        self.assertTrue(out['ok'], out)
        nas = self.ps_nas(info['server_id'])
        self.assertEqual(1234, nas['file_interfaces'][0]['vlan_id'])
        out = self.run_driver('teardown', server_details=out['result'])
        self.assertTrue(out['ok'], out)
        self.assertIsNone(self.ps_nas(info['server_id']))

    def test_backend_init_with_unreachable_array_reports_connectivity(self):
        out = self.run_driver('connect', conf={
            'host': '127.0.0.1:9', 'user': 'admin', 'password': 'x',
            'dhss': True})
        self.assertFalse(out['ok'], out)
        self.assertIn('BadConfigurationException', out['error']['type'])
        self.assertIn('Unable to connect', out['error']['message'])

    def test_backend_init_with_wrong_credentials_is_refused(self):
        out = self.run_driver('connect', conf={
            'host': self.ps['host'], 'user': self.ps['user'],
            'password': 'definitely-not-the-password', 'dhss': True})
        self.assertFalse(out['ok'], out)
        self.assertIn('BadConfigurationException', out['error']['type'])
        self.assertNotIn('definitely-not-the-password',
                         out['error']['message'])


# ----------------------------------------------------------------------
# Unreachable backend as seen by Manila (needs powerstore_dhss_unreachable)
# ----------------------------------------------------------------------
class TestPowerStoreDHSSUnreachableBackend(_DHSSEdgeBase):
    """tc_dhss_init_002 through the Manila API.

    Requires an enabled DHSS=True PowerStore backend section named
    ``powerstore_dhss_unreachable`` whose ``dell_nas_backend_host`` points to
    a closed port, e.g. ``127.0.0.1:9``.
    """
    __test__ = True
    SECTION = 'powerstore_dhss_unreachable'

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSUnreachableBackend, cls).resource_setup()
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read(MANILA_CONF)
        enabled = parser.get('DEFAULT', 'enabled_share_backends',
                             fallback='')
        if cls.SECTION not in [b.strip() for b in enabled.split(',')]:
            raise cls.skipException("%s backend is not enabled" % cls.SECTION)
        cls.bad_type = cls.create_share_type(
            True, backend_name=parser.get(
                cls.SECTION, 'share_backend_name', fallback=cls.SECTION))

    def test_unreachable_backend_is_not_scheduled_and_others_stay_up(self):
        pools = self.shares_client.list_pools(detail=True)['pools']
        sections = {p['name'].split('@')[1].split('#')[0] for p in pools}
        self.assertNotIn(self.SECTION, sections, pools)
        self.assertIn(self.ps['section'], sections)
        before = self.ps_nas_names()
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'],
                                  share_type_id=self.bad_type['id'],
                                  wait=False)
        self.track_share(share['id'])
        share = self.wait_share_status_any(share['id'], ('error',))
        self.assertEqual('error', share['status'])
        self.assertEqual(before, self.ps_nas_names())
        healthy = self.create_share('NFS', self.new_share_network()['id'])
        self.assertEqual('available', healthy['status'])


# ----------------------------------------------------------------------
# Failure recovery: connectivity loss, retry, out-of-band deletion
# ----------------------------------------------------------------------
class TestPowerStoreDHSSFailureRecovery(_DHSSEdgeBase):
    __test__ = True

    def test_connectivity_loss_mid_creation_errors_then_recovers(self):
        block, unblock = self.block_array()
        sn = self.new_share_network()
        started = int(time.time()) - 2
        share = self.create_share('NFS', sn['id'], wait=False)
        self.track_share(share['id'])
        server_id = self.wait_until(
            lambda: (self.servers_for(sn['id']) or [{}])[0].get('id'),
            120, "share server record")
        self.wait_until(lambda: self.ps_nas_exists(server_id), 600,
                        "NAS server %s creation" % server_id, interval=0.2)
        block()
        try:
            share = self.wait_share_status_any(share['id'], ('error',))
            self.wait_server_status(sn['id'], 'error')
        finally:
            unblock()
        self.assertEqual('error', share['status'])
        log = self.journal_since(M_SHR_UNIT, started)
        if log is not None:
            self.assertIn("Failed to set up share server %s" % server_id,
                          log)
        self.delete_share(share['id'])
        self.delete_share_server_and_wait(server_id)
        self.wait_until(lambda: self.ps_nas(server_id) is None, 120,
                        "NAS server %s removal after recovery" % server_id)
        retry = self.create_share('NFS', sn['id'])
        self.assertEqual('available', retry['status'])
        self.assertNotEqual(server_id, retry['share_server_id'])
        self.assertIsNotNone(self.nas_of(retry))

    def test_retry_after_failed_creation_succeeds(self):
        if self.neutron_network.get('provider:network_type') != 'vlan':
            self.skipTest("requires a vlan provider network")
        net, subnet = self.create_neutron_network(
            '10.247.107.0/24', ('10.247.107.60', '10.247.107.60'),
            vlan=349, gateway='10.247.107.1')
        holder = self.ps_request('POST', '/nas_server', {
            'name': data_utils.rand_name('zz-ps-dhss-holder')})
        self.assertEqual(201, holder.status_code, holder.text)
        holder_id = holder.json()['id']
        self.addCleanup(self.ps_delete_nas, holder_id)
        resp = self.ps_request('POST', '/file_interface', {
            'nas_server_id': holder_id, 'ip_address': '10.247.107.60',
            'prefix_length': 24, 'vlan_id': 349,
            'gateway': '10.247.107.1'})
        self.assertEqual(201, resp.status_code, resp.text)
        sn = self.new_share_network(subnet_id=subnet['id'], net_id=net['id'])
        before = self.ps_nas_names()
        share = self.create_share('NFS', sn['id'], wait=False)
        self.track_share(share['id'])
        share = self.wait_share_status_any(share['id'], ('error',))
        self.wait_server_status(sn['id'], 'error')
        self.assertEqual(before, self.ps_nas_names())
        failed_server = self.servers_for(sn['id'])[0]['id']
        self.delete_share(share['id'])
        self.delete_share_server_and_wait(failed_server)
        self.ps_delete_nas(holder_id)
        retry = self.create_share('NFS', sn['id'])
        self.assertEqual('available', retry['status'])
        self.assertNotEqual(failed_server, retry['share_server_id'])
        nas = self.nas_of(retry)
        self.assertEqual('10.247.107.60',
                         nas['file_interfaces'][0]['ip_address'])

    def test_out_of_band_nas_deletion_fails_next_operation_and_recovers(self):
        started = int(time.time()) - 2
        sn = self.new_share_network()
        first = self.create_share('NFS', sn['id'])
        server_id = first['share_server_id']
        nas = self.nas_of(first)
        _server, details = self.server_of(first)
        context = {'id': server_id, 'backend_details': details}
        self.delete_share(first['id'])
        self.ps_delete_nas(nas['id'])
        self.assertIsNone(self.ps_nas(server_id))
        out = self.run_driver('ensure_share', conf=self.driver_conf(),
                              share={'id': first['id'], 'name': 'x'},
                              share_server=context)
        self.assertFalse(out['ok'], out)
        self.assertIn('was not found on the PowerStore array',
                      out['error']['message'])
        self.assertIn(nas['id'], out['error']['message'])
        pools = self.run_driver('pools', conf=self.driver_conf(),
                                share_server=context)
        self.assertTrue(pools['ok'], pools)
        self.assertEqual([], pools['result'])
        self.assertTrue(any('event=nas_server_missing' in line
                            for line in pools['logs']), pools['logs'])
        orphan = self.create_share('NFS', sn['id'], wait=False)
        self.track_share(orphan['id'])
        orphan = self.wait_share_status_any(orphan['id'], ('error',))
        self.assertEqual('error', orphan['status'])
        self.assertEqual(server_id, orphan['share_server_id'])
        log = self.journal_since(M_SHR_UNIT, started)
        if log is not None:
            self.assertIn('event=nas_server_missing', log)
            self.assertIn('was not found on the PowerStore array', log)
        self.delete_share(orphan['id'])
        self.delete_share_server_and_wait(server_id)
        fresh = self.create_share('NFS', sn['id'])
        self.assertNotEqual(server_id, fresh['share_server_id'])
        self.assertIsNotNone(self.nas_of(fresh))


# ----------------------------------------------------------------------
# Access rules are applied atomically
# ----------------------------------------------------------------------
class TestPowerStoreDHSSAccessAtomicity(_DHSSEdgeBase):
    __test__ = True

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSAccessAtomicity, cls).resource_setup()
        cls.network = cls.create_share_network()

    def test_failed_cifs_rule_keeps_prior_acl(self):
        share = self.create_share('CIFS', self.network['id'])
        smb = self.ps_smb_share(self.backend_name(share['id']))
        good = self.add_rule(share['id'], 'user', 'Administrator', 'rw')
        self.assertEqual('active', good['state'])
        bad = self.add_rule(share['id'], 'user', 'no_such_local_user', 'rw')
        self.assertEqual('error', bad['state'])
        acl = self.ps_request('POST', '/smb_share/%s/get_acl' % smb['id'])
        self.assertEqual(200, acl.status_code, acl.text)
        self.assertIn('administrator', acl.text.lower())
        self.assertNotIn('no_such_local_user', acl.text.lower())

    def test_rejected_nfs_rule_keeps_prior_export_hosts(self):
        share = self.create_share('NFS', self.network['id'])
        name = self.backend_name(share['id'])
        good = self.add_rule(share['id'], 'ip', '192.0.2.40', 'rw')
        self.assertEqual('active', good['state'])
        try:
            bad = self.add_rule(share['id'], 'user', 'alice', 'rw')
            self.assertEqual('error', bad['state'])
        except lib_exc.BadRequest:
            pass
        export = self.ps_nfs_export(name)
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.40'))


# ----------------------------------------------------------------------
# Audit logging of NAS server lifecycle (SEC-AUD-001)
# ----------------------------------------------------------------------
class TestPowerStoreDHSSAuditLog(_DHSSEdgeBase):
    __test__ = True

    def test_nas_server_create_and_delete_are_logged_with_identifiers(self):
        started = int(time.time()) - 2
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        server_id = share['share_server_id']
        nas_id = self.nas_of(share)['id']
        self.delete_share(share['id'])
        self.shares_client.delete_share_server(server_id)
        self.shares_client.wait_for_resource_deletion(server_id=server_id)
        log = self.journal_since(M_SHR_UNIT, started)
        if log is None:
            self.skipTest("journal of %s not readable" %
                          M_SHR_UNIT)
        subnet_id = self.neutron_subnet_id
        self.assertRegex(
            log, r"Created NAS server %s with ID %s for share server %s "
            r"\(share network .*, neutron subnet %s\)" %
            (server_id, nas_id, server_id, subnet_id))
        self.assertRegex(
            log, r"Tearing down share server %s with NAS server ID %s" %
            (server_id, nas_id))
        self.assertRegex(log, r"Successfully deleted NAS server %s" % nas_id)
        self.assertNotIn(self.ps['password'], log)


# ----------------------------------------------------------------------
# Security hardening: timeout, TLS policy, input validation, audit records
# (BR AC-024, AC-025, AC-026, SEC-TLS-001, SEC-INP-002, SEC-AUD-001)
# ----------------------------------------------------------------------
class TestPowerStoreDHSSSecurity(_DHSSEdgeBase):
    __test__ = True

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSSecurity, cls).resource_setup()
        cls.network = cls.create_share_network()

    def has_log(self, out, text):
        return any(text in line for line in out['logs'])

    def test_tls_override_is_refused_without_non_production_declaration(self):
        out = self.run_driver('connect', conf=self.driver_conf(
            non_production=False))
        self.assertFalse(out['ok'], out)
        self.assertIn('BadConfigurationException', out['error']['type'])
        self.assertIn('dell_non_production_mode', out['error']['message'])
        self.assertTrue(self.has_log(
            out, 'event=tls_validation_override_refused'), out['logs'])

    def test_tls_override_on_non_production_backend_reports_degraded(self):
        out = self.run_driver('connect', conf=self.driver_conf())
        self.assertTrue(out['ok'], out)
        self.assertTrue(out['result']['degraded'])
        self.assertTrue(self.has_log(out, 'event=tls_validation_disabled'),
                        out['logs'])
        stats = self.run_driver('stats', conf=self.driver_conf())
        self.assertTrue(stats['ok'], stats)
        self.assertTrue(stats['result']['backend_degraded'])
        self.assertIn('TLS', stats['result']['degraded_reason'])

    def test_tls_override_on_dhss_false_backend_only_warns(self):
        if not self.dhss_false_conf:
            self.skipTest("No DHSS=False backend configured")
        conf = self.driver_conf(
            dhss=False, non_production=False,
            nas_server=self.dhss_false_conf['nas_server'])
        out = self.run_driver('connect', conf=conf)
        self.assertTrue(out['ok'], out)
        self.assertTrue(out['result']['degraded'])
        self.assertTrue(self.has_log(out, 'event=tls_validation_disabled'),
                        out['logs'])

    def test_request_to_blackholed_array_times_out_instead_of_hanging(self):
        block, _unblock = self.block_array(drop=True)
        block()
        started = time.time()
        out = self.run_driver('connect', conf=self.driver_conf(timeout=4))
        elapsed = time.time() - started
        self.assertFalse(out['ok'], out)
        self.assertIn('Unable to connect', out['error']['message'])
        self.assertTrue(self.has_log(out, 'event=request_timeout'),
                        out['logs'])
        self.assertLess(elapsed, 60)

    def test_authentication_failure_is_audited_without_secret(self):
        out = self.run_driver('connect', conf=self.driver_conf(
            password='definitely-not-the-password'))
        self.assertFalse(out['ok'], out)
        self.assertTrue(self.has_log(out, 'event=authentication_failure'),
                        out['logs'])
        self.assertFalse(self.has_log(out, 'definitely-not-the-password'))

    def test_every_host_nfs_rule_is_rejected_before_the_array(self):
        started = int(time.time()) - 2
        share = self.create_share('NFS', self.network['id'])
        name = self.backend_name(share['id'])
        try:
            bad = self.add_rule(share['id'], 'ip', '0.0.0.0/0', 'rw')
            self.assertEqual('error', bad['state'])
        except lib_exc.BadRequest:
            pass
        export = self.ps_nfs_export(name)
        self.assertFalse(self.hosts_contain(
            export['read_write_root_hosts'], '0.0.0.0'))
        log = self.journal_since(M_SHR_UNIT, started)
        if log is not None:
            self.assertIn('event=access_rule_update_failed share=%s' %
                          self.instance_id(share), log)

    def test_access_grant_and_revoke_are_audited_with_rule_details(self):
        started = int(time.time()) - 2
        share = self.create_share('NFS', self.network['id'])
        rule = self.add_rule(share['id'], 'ip', '192.0.2.77', 'ro')
        self.assertEqual('active', rule['state'])
        self.delete_rule(share['id'], rule['id'])
        log = self.journal_since(M_SHR_UNIT, started)
        if log is None:
            self.skipTest("journal not readable")
        iid = self.instance_id(share)
        self.assertIn('event=access_grant share=%s rule=%s type=ip level=ro '
                      'value=192.0.2.77' % (iid, rule['id']), log)
        self.assertIn('event=access_revoke share=%s rule=%s type=ip level=ro '
                      'value=192.0.2.77' % (iid, rule['id']), log)

    def test_access_rule_on_share_of_another_server_is_refused(self):
        other_net = self.create_share_network()
        mine = self.create_share('NFS', self.network['id'])
        other = self.create_share('NFS', other_net['id'])
        _srv, details = self.server_of(other)
        context = {'id': other['share_server_id'],
                   'backend_details': details}
        export = self.ps_nfs_export(self.backend_name(mine['id']))
        before = list(export['read_write_root_hosts'] or [])
        out = self.run_driver(
            'update_access', conf=self.driver_conf(),
            share={'id': mine['id'], 'name': self.backend_name(mine['id']),
                   'display_name': 'x', 'share_proto': 'NFS'},
            share_server=context,
            rules=[{'access_type': 'ip', 'access_to': '192.0.2.99',
                    'access_level': 'rw', 'access_id': 'r1'}])
        self.assertFalse(out['ok'], out)
        self.assertIn('InvalidShareAccess', out['error']['type'])
        self.assertTrue(self.has_log(
            out, 'event=cross_share_network_access_refused'), out['logs'])
        after = self.ps_nfs_export(self.backend_name(mine['id']))
        self.assertEqual(before, list(after['read_write_root_hosts'] or []))

    def test_invalid_share_server_identifier_is_rejected_without_nas(self):
        before = self.ps_nas_names()
        info = {
            'server_id': 'bad name;rm', 'share_network_id': 'net-1',
            'segmentation_id': None, 'network_type': 'flat',
            'cidr': '192.168.1.0/24',
            'network_allocations': [{
                'ip_address': '192.168.1.10', 'gateway': '192.168.1.1',
                'cidr': '192.168.1.0/24'}]}
        out = self.run_driver('setup', conf=self.driver_conf(),
                              network_info=info)
        self.assertFalse(out['ok'], out)
        self.assertIn('NetworkBadConfigurationException',
                      out['error']['type'])
        self.assertEqual(before, self.ps_nas_names())


class TestPowerStoreDHSSFunctional(PowerStoreDHSSBase,
                                   test.BaseTestCase):
    """PowerStore DHSS=True core lifecycle against a live array."""

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSFunctional, cls).resource_setup()
        cls.load_neutron_resources()
        cls.share_type = cls.create_share_type(True)
        cls.network = cls.create_share_network()
        cls._seed_share = None

    def seed(self):
        cls = type(self)
        if cls._seed_share is None:
            cls._seed_share = self.create_share('NFS', self.network['id'])
        return cls._seed_share

    # ------------------------------------------------------------------
    # capability reporting
    # ------------------------------------------------------------------
    def test_backend_pool_reports_dhss_capabilities(self):
        pools = self.shares_client.list_pools(detail=True)['pools']
        mine = [p for p in pools
                if p['name'].split('@')[1].split('#')[0] ==
                self.ps['section']]
        self.assertEqual(1, len(mine), pools)
        caps = mine[0]['capabilities']
        self.assertTrue(caps['share_server_multiple_subnet_support'])
        self.assertEqual('NFS_CIFS', caps['storage_protocol'])
        self.assertEqual(self.driver_version(), caps['driver_version'])
        self.assertTrue(caps['snapshot_support'])
        self.assertTrue(caps['revert_to_snapshot_support'])
        self.assertTrue(caps['create_share_from_snapshot_support'])
        self.assertGreater(caps['total_capacity_gb'], 0)
        self.assertEqual(self.ps['backend_name'],
                         caps['share_backend_name'])

    # ------------------------------------------------------------------
    # share server / NAS server creation
    # ------------------------------------------------------------------
    def test_share_server_created_for_share_network(self):
        share = self.seed()
        server, details = self.server_of(share)
        self.assertEqual('active', server['status'])
        self.assertEqual(self.network['id'], server['share_network_id'])
        self.assertIn(self.ps['section'], server['host'])
        self.assertEqual(server['id'], details['share_server_name'])
        self.assertEqual(self.nas_of(share)['id'], details['nas_server_id'])

    def test_backend_details_do_not_expose_secrets(self):
        _, details = self.server_of(self.seed())
        allowed = {'share_server_name', 'nas_server_id', 'share_network_id'}
        self.assertTrue(set(details) <= allowed, details)
        for key, value in details.items():
            self.assertNotIn('password', key.lower())
            self.assertNotIn('password', str(value).lower())
            self.assertNotIn(self.ps['password'], str(value))

    def test_nas_server_created_with_nfs_and_smb_services(self):
        share = self.seed()
        server, _ = self.server_of(share)
        nas = self.nas_of(share)
        self.assertEqual(server['id'], nas['name'])
        self.assertEqual('Started', nas['operational_status'])
        self.assertEqual(1, len(nas['nfs_servers']))
        self.assertTrue(nas['nfs_servers'][0]['is_nfsv3_enabled'])
        self.assertFalse(nas['nfs_servers'][0]['is_nfsv4_enabled'])
        self.assertEqual(1, len(nas['smb_servers']))
        smb = nas['smb_servers'][0]
        self.assertTrue(smb['is_standalone'])
        self.assertEqual(server['id'][:15].upper(), smb['netbios_name'])

    def test_file_interface_matches_neutron_allocation(self):
        share = self.seed()
        nas = self.nas_of(share)
        self.assertEqual(1, len(nas['file_interfaces']))
        iface = nas['file_interfaces'][0]
        subnet = self.neutron_subnet
        network = ipaddress.ip_network(subnet['cidr'])
        self.assertIn(ipaddress.ip_address(iface['ip_address']), network)
        self.assertEqual(network.prefixlen, iface['prefix_length'])
        self.assertEqual(subnet['gateway_ip'], iface['gateway'])
        segmentation = self.neutron_network.get('provider:segmentation_id')
        if self.neutron_network.get('provider:network_type') == 'vlan':
            self.assertEqual(segmentation, iface['vlan_id'])
        pools = subnet['allocation_pools']
        in_pool = any(
            ipaddress.ip_address(p['start']) <=
            ipaddress.ip_address(iface['ip_address']) <=
            ipaddress.ip_address(p['end']) for p in pools)
        self.assertTrue(in_pool, "interface IP outside Neutron pool")
        self.assertEqual(
            iface['ip_address'],
            self.ip_from_path(self.export_paths(share['id'])[0]))

    # ------------------------------------------------------------------
    # share provisioning
    # ------------------------------------------------------------------
    def test_nfs_share_filesystem_and_export_on_share_server_nas(self):
        share = self.seed()
        nas = self.nas_of(share)
        locations = self.export_locations(share['id'])
        self.assertEqual(1, len(locations))
        self.assertTrue(locations[0]['preferred'])
        name = self.backend_name(share['id'])
        self.assertRegex(locations[0]['path'], r':/%s$' % name)
        fs = self.ps_fs(name)
        self.assertIsNotNone(fs)
        self.assertEqual(nas['id'], fs['nas_server_id'])
        self.assertEqual(share['size'] * GIB, fs['size_total'])
        export = self.ps_nfs_export(name)
        self.assertIsNotNone(export)
        self.assertEqual(fs['id'], export['file_system_id'])

    def test_cifs_share_filesystem_and_smb_share_on_share_server_nas(self):
        share = self.create_share('CIFS', self.network['id'])
        nas = self.nas_of(share)
        paths = self.export_paths(share['id'])
        self.assertTrue(paths[0].startswith('\\\\'), paths)
        name = self.backend_name_from_path(paths[0])
        fs = self.ps_fs(name)
        self.assertIsNotNone(fs)
        self.assertEqual(nas['id'], fs['nas_server_id'])
        smb = self.ps_smb_share(name)
        self.assertIsNotNone(smb)
        self.assertEqual(fs['id'], smb['file_system_id'])
        self.assertEqual(nas['file_interfaces'][0]['ip_address'],
                         self.ip_from_path(paths[0]))

    def test_nfs_and_cifs_shares_share_one_server_and_ip(self):
        nfs = self.seed()
        cifs = self.create_share('CIFS', self.network['id'])
        self.assertEqual(nfs['share_server_id'], cifs['share_server_id'])
        self.assertEqual(
            self.ip_from_path(self.export_paths(nfs['id'])[0]),
            self.ip_from_path(self.export_paths(cifs['id'])[0]))
        self.assertEqual(
            1, len(self.shares_client.list_share_servers(
                {'share_network': self.network['id']})['share_servers']))

    def test_second_share_reuses_existing_nas_server(self):
        first = self.seed()
        before = self.ps_nas_names()
        second = self.create_share('NFS', self.network['id'])
        self.assertEqual(first['share_server_id'],
                         second['share_server_id'])
        self.assertEqual(before, self.ps_nas_names())

    def test_extend_share(self):
        share = self.create_share('NFS', self.network['id'])
        new_size = share['size'] + 1
        self.shares_client.extend_share(share['id'], new_size)
        share = self.wait_share(share['id'])
        self.assertEqual(new_size, share['size'])
        fs = self.ps_fs(self.backend_name(share['id']))
        self.assertEqual(new_size * GIB, fs['size_total'])

    def test_shrink_share(self):
        share = self.create_share('NFS', self.network['id'], size=5)
        self.shares_client.shrink_share(share['id'], 4)
        share = self.wait_share(share['id'])
        self.assertEqual(4, share['size'])
        fs = self.ps_fs(self.backend_name(share['id']))
        self.assertEqual(4 * GIB, fs['size_total'])

    def test_delete_share_removes_backend_objects_keeps_nas_server(self):
        keep = self.seed()
        share = self.create_share('NFS', self.network['id'])
        name = self.backend_name(share['id'])
        self.assertIsNotNone(self.ps_fs(name))
        self.delete_share(share['id'])
        self.wait_until(lambda: self.ps_fs(name) is None, 120,
                        "filesystem %s removal" % name)
        self.assertIsNone(self.ps_nfs_export(name))
        self.assertIsNotNone(self.nas_of(keep))
        server, _ = self.server_of(keep)
        self.assertEqual('active', server['status'])

    # ------------------------------------------------------------------
    # snapshots
    # ------------------------------------------------------------------
    def test_snapshot_create_and_delete(self):
        share = self.create_share('NFS', self.network['id'])
        fs = self.ps_fs(self.backend_name(share['id']))
        snap = self.create_snapshot(share['id'])
        self.assertEqual(share['id'], snap['share_id'])
        children = self.ps_get('/file_system?parent_id=eq.%s&select=id,name'
                               % fs['id'])
        self.assertEqual(1, len(children), children)
        self.delete_snapshot(snap['id'])
        self.wait_until(
            lambda: not self.ps_get(
                '/file_system?parent_id=eq.%s&select=id' % fs['id']),
            120, "backend snapshot removal")

    def test_create_share_from_snapshot_lands_on_same_nas_server(self):
        share = self.create_share('NFS', self.network['id'])
        snap = self.create_snapshot(share['id'])
        clone = self.create_share('NFS', self.network['id'],
                                  snapshot_id=snap['id'])
        self.assertEqual(share['share_server_id'], clone['share_server_id'])
        name = self.backend_name(clone['id'])
        fs = self.ps_fs(name)
        self.assertIsNotNone(fs)
        self.assertEqual(self.nas_of(share)['id'], fs['nas_server_id'])
        self.assertIsNotNone(self.ps_nfs_export(name))
        self.assertEqual(
            self.ip_from_path(self.export_paths(share['id'])[0]),
            self.ip_from_path(self.export_paths(clone['id'])[0]))

    def test_create_share_from_snapshot_with_larger_size(self):
        share = self.create_share('NFS', self.network['id'])
        snap = self.create_snapshot(share['id'])
        clone = self.create_share('NFS', self.network['id'],
                                  snapshot_id=snap['id'],
                                  size=share['size'] + 2)
        fs = self.ps_fs(self.backend_name(clone['id']))
        self.assertEqual((share['size'] + 2) * GIB, fs['size_total'])

    def test_cifs_share_from_snapshot(self):
        share = self.create_share('CIFS', self.network['id'])
        snap = self.create_snapshot(share['id'])
        clone = self.create_share('CIFS', self.network['id'],
                                  snapshot_id=snap['id'])
        name = self.backend_name(clone['id'])
        self.assertIsNotNone(self.ps_smb_share(name))
        self.assertEqual(share['share_server_id'], clone['share_server_id'])

    def test_revert_share_to_snapshot(self):
        share = self.create_share('NFS', self.network['id'])
        snap = self.create_snapshot(share['id'])
        self.shares_client.revert_to_snapshot(share['id'], snap['id'])
        share = self.wait_share(share['id'])
        self.assertEqual('available', share['status'])
        self.assertEqual('available', self.wait_snapshot(snap['id'])['status'])

    # ------------------------------------------------------------------
    # access rules
    # ------------------------------------------------------------------
    def test_nfs_access_rules_rw_ro_cidr_applied_on_backend(self):
        share = self.create_share('NFS', self.network['id'])
        name = self.backend_name(share['id'])
        rw1 = self.add_rule(share['id'], 'ip', '192.0.2.10', 'rw')
        ro = self.add_rule(share['id'], 'ip', '192.0.2.0/24', 'ro')
        rw2 = self.add_rule(share['id'], 'ip', '198.51.100.7', 'rw')
        for rule in (rw1, ro, rw2):
            self.assertEqual('active', rule['state'])
        export = self.ps_nfs_export(name)
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.10'))
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '198.51.100.7'))
        self.assertTrue(self.hosts_contain(
            export['read_only_hosts'], '192.0.2.0'))

    def test_nfs_access_revoke_updates_backend(self):
        share = self.create_share('NFS', self.network['id'])
        name = self.backend_name(share['id'])
        rule1 = self.add_rule(share['id'], 'ip', '192.0.2.20', 'rw')
        rule2 = self.add_rule(share['id'], 'ip', '192.0.2.21', 'rw')
        self.delete_rule(share['id'], rule1['id'])
        export = self.ps_nfs_export(name)
        self.assertFalse(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.20'))
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.21'))
        self.delete_rule(share['id'], rule2['id'])
        export = self.ps_nfs_export(name)
        self.assertEqual([], export['read_write_root_hosts'])
        self.assertEqual([], export['read_only_hosts'])

    def test_cifs_access_administrator_acl_applied_on_backend(self):
        share = self.create_share('CIFS', self.network['id'])
        name = self.backend_name(share['id'])
        smb = self.ps_smb_share(name)
        rule = self.add_rule(share['id'], 'user', 'Administrator', 'rw')
        self.assertEqual('active', rule['state'])
        acl = self.ps_request('POST', '/smb_share/%s/get_acl' % smb['id'])
        self.assertEqual(200, acl.status_code, acl.text)
        self.assertIn('administrator', acl.text.lower())
        self.delete_rule(share['id'], rule['id'])
        acl = self.ps_request('POST', '/smb_share/%s/get_acl' % smb['id'])
        self.assertNotIn('administrator', acl.text.lower())

    def test_cifs_access_unresolvable_user_goes_to_error_then_recovers(self):
        share = self.create_share('CIFS', self.network['id'])
        bad = self.add_rule(share['id'], 'user', 'no_such_local_user', 'rw')
        self.assertEqual('error', bad['state'])
        self.delete_rule(share['id'], bad['id'])
        good = self.add_rule(share['id'], 'user', 'Administrator', 'rw')
        self.assertEqual('active', good['state'])

    def test_nfs_access_user_type_is_rejected(self):
        share = self.create_share('NFS', self.network['id'])
        try:
            rule = self.add_rule(share['id'], 'user', 'alice', 'rw')
        except lib_exc.BadRequest:
            return
        self.assertEqual('error', rule['state'])
        self.delete_rule(share['id'], rule['id'])
        good = self.add_rule(share['id'], 'ip', '192.0.2.30', 'rw')
        self.assertEqual('active', good['state'])

    # ------------------------------------------------------------------
    # negative
    # ------------------------------------------------------------------
    def test_nfs_access_invalid_ip_rejected_by_api(self):
        share = self.create_share('NFS', self.network['id'])
        self.assertRaises(
            lib_exc.BadRequest, self.shares_client.create_access_rule,
            share['id'], access_type='ip', access_to='not-an-ip',
            access_level='rw')

    def test_create_dhss_share_without_share_network_is_rejected(self):
        self.assertRaises(
            lib_exc.BadRequest, self.shares_client.create_share,
            share_protocol='NFS', size=self.TEST_SIZE,
            share_type_id=self.share_type['id'])

    def test_delete_share_server_with_shares_is_refused(self):
        share = self.seed()
        server, _ = self.server_of(share)
        self.assertRaises(lib_exc.Conflict,
                          self.shares_client.delete_share_server,
                          server['id'])
        self.assertIsNotNone(self.ps_nas(server['id']))

    def test_share_below_backend_minimum_size_is_not_scheduled(self):
        before = self.ps_nas_names()
        share = self.create_share('NFS', self.network['id'], size=1,
                                  wait=False)
        share = self.wait_share_status_any(share['id'], ('error',))
        self.assertEqual('error', share['status'])
        self.assertEqual(before, self.ps_nas_names())


F = 'TestPowerStoreDHSSFunctional.'
ISO = 'TestPowerStoreDHSSIsolation.'
LIFE = 'TestPowerStoreDHSSLifecycle.'
NET = 'TestPowerStoreDHSSNetworkValidation.'
COMPAT = 'TestPowerStoreDHSSFalseCompat.'
RESTART = 'TestPowerStoreDHSSServiceRestart.'
PRE = 'TestPowerStoreDHSSPreflight.'
UNREACH = 'TestPowerStoreDHSSUnreachableBackend.'
RECOVER = 'TestPowerStoreDHSSFailureRecovery.'
ATOMIC = 'TestPowerStoreDHSSAccessAtomicity.'
AUDIT = 'TestPowerStoreDHSSAuditLog.'
SEC = 'TestPowerStoreDHSSSecurity.'

TC_MAP = {
    'tc_dhss_init_001': [F + 'test_backend_pool_reports_dhss_capabilities'],
    'tc_dhss_init_002': [
        PRE + 'test_backend_init_with_unreachable_array_reports_connectivity',
        UNREACH + 'test_unreachable_backend_is_not_scheduled_and_others'
                  '_stay_up'],
    'tc_dhss_compat_001': [
        COMPAT + 'test_dhss_false_nfs_share_uses_configured_nas_server',
        COMPAT + 'test_dhss_false_access_snapshot_extend_revert'],
    'tc_nas_create_001': [
        F + 'test_share_server_created_for_share_network',
        F + 'test_nas_server_created_with_nfs_and_smb_services'],
    'tc_nas_create_002': [
        ISO + 'test_two_share_networks_get_independent_nas_servers'],
    'tc_nas_rollback_001': [
        PRE + 'test_vlan_id_out_of_range_is_rejected_before_any_array_call'],
    'tc_nas_rollback_002': [
        NET + 'test_ip_conflict_rolls_back_created_nas_server'],
    'tc_nas_rollback_003': [
        RECOVER + 'test_connectivity_loss_mid_creation_errors_then_recovers'],
    'tc_nas_rollback_004': [
        RECOVER + 'test_retry_after_failed_creation_succeeds'],
    'tc_network_config_001': [
        F + 'test_file_interface_matches_neutron_allocation'],
    'tc_network_validation_001': [
        PRE + 'test_valid_ip_and_gateway_within_cidr_pass_validation'],
    'tc_network_validation_002': [
        PRE + 'test_ip_outside_cidr_is_rejected_before_any_array_call'],
    'tc_network_validation_003': [
        PRE + 'test_gateway_outside_cidr_is_rejected_before_any_array_call'],
    'tc_network_validation_004': [
        NET + 'test_ip_conflict_rolls_back_created_nas_server'],
    'tc_share_provision_001': [
        F + 'test_nfs_share_filesystem_and_export_on_share_server_nas'],
    'tc_share_provision_002': [
        ISO + 'test_two_share_networks_get_independent_nas_servers',
        ISO + 'test_access_rule_on_one_network_does_not_touch_the_other'],
    'tc_nas_delete_001': [
        LIFE + 'test_server_teardown_removes_nas_and_allows_network_delete'],
    'tc_nas_delete_002': [
        F + 'test_delete_share_server_with_shares_is_refused',
        LIFE + 'test_share_server_delete_with_share_is_refused_and_nas_kept'],
    'tc_inventory_001': [
        RESTART + 'test_share_server_state_survives_manila_share_restart'],
    'tc_inventory_002': [
        RECOVER + 'test_out_of_band_nas_deletion_fails_next_operation'
                  '_and_recovers'],
    'tc_access_rule_001': [
        F + 'test_nfs_access_rules_rw_ro_cidr_applied_on_backend'],
    'tc_access_rule_002': [F + 'test_nfs_access_revoke_updates_backend'],
    'tc_access_rule_003': [
        ATOMIC + 'test_failed_cifs_rule_keeps_prior_acl',
        ATOMIC + 'test_rejected_nfs_rule_keeps_prior_export_hosts'],
    'tc_extend_shrink_001': [F + 'test_extend_share', F + 'test_shrink_share'],
    'tc_snapshot_001': [
        F + 'test_snapshot_create_and_delete',
        F + 'test_create_share_from_snapshot_lands_on_same_nas_server'],
    'tc_revert_001': [F + 'test_revert_share_to_snapshot'],
    'tc_vlan_validation_001': [
        PRE + 'test_vxlan_segmentation_id_is_not_used_as_vlan_id'],
    'hardening_tls': [
        SEC + 'test_tls_override_is_refused_without_non_production'
              '_declaration',
        SEC + 'test_tls_override_on_non_production_backend_reports_degraded',
        SEC + 'test_tls_override_on_dhss_false_backend_only_warns'],
    'hardening_request_timeout': [
        SEC + 'test_request_to_blackholed_array_times_out_instead_of_hanging'],
    'hardening_access_validation': [
        SEC + 'test_every_host_nfs_rule_is_rejected_before_the_array',
        SEC + 'test_invalid_share_server_identifier_is_rejected_without_nas',
        F + 'test_nfs_access_user_type_is_rejected'],
    'hardening_audit': [
        AUDIT + 'test_nas_server_create_and_delete_are_logged_with'
                '_identifiers',
        SEC + 'test_access_grant_and_revoke_are_audited_with_rule_details',
        SEC + 'test_authentication_failure_is_audited_without_secret'],
    'hardening_cross_server_access': [
        SEC + 'test_access_rule_on_share_of_another_server_is_refused'],
    'hardening_missing_nas_server': [
        RECOVER + 'test_out_of_band_nas_deletion_fails_next_operation'
                  '_and_recovers'],
}

PLAN_CASES = (
    'tc_dhss_init_001', 'tc_dhss_init_002', 'tc_dhss_compat_001',
    'tc_nas_create_001', 'tc_nas_create_002', 'tc_nas_rollback_001',
    'tc_nas_rollback_002', 'tc_nas_rollback_003', 'tc_nas_rollback_004',
    'tc_network_config_001', 'tc_network_validation_001',
    'tc_network_validation_002', 'tc_network_validation_003',
    'tc_network_validation_004', 'tc_share_provision_001',
    'tc_share_provision_002', 'tc_nas_delete_001', 'tc_nas_delete_002',
    'tc_inventory_001', 'tc_inventory_002', 'tc_access_rule_001',
    'tc_access_rule_002', 'tc_access_rule_003', 'tc_extend_shrink_001',
    'tc_snapshot_001', 'tc_revert_001', 'tc_vlan_validation_001')


class TestTraceability(unittest.TestCase):
    """Offline check that the test-plan mapping is complete and valid."""

    def test_every_plan_case_is_mapped(self):
        self.assertEqual([], [tc for tc in PLAN_CASES if not TC_MAP.get(tc)])

    def test_every_mapped_test_exists(self):
        missing = []
        for tests in TC_MAP.values():
            for name in tests:
                cls, _, method = name.partition('.')
                if not callable(getattr(globals().get(cls), method, None)):
                    missing.append(name)
        self.assertEqual([], missing)
