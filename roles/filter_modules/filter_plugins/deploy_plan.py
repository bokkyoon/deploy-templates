import importlib.util
import os


def _load_module_ports():
    """Charge le plugin module_ports (meme dossier, sinon filter_plugins/
    a la racine du projet) pour partager la normalisation des ports."""
    here = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.abspath(os.path.join(here, os.pardir, os.pardir, os.pardir))
    candidates = [
        os.path.join(here, 'module_ports.py'),
        os.path.join(project_root, 'filter_plugins', 'module_ports.py'),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            spec = importlib.util.spec_from_file_location('deploy_plan_module_ports', candidate)
            plugin = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(plugin)
            return plugin
    raise ImportError('module_ports.py introuvable (cherche dans %s)' % ', '.join(candidates))


_module_ports = _load_module_ports()
published_ports = _module_ports.published_ports
module_routes = _module_ports.module_routes


def _build_secrets_db(secrets_list):
    # Même logique que inject_secrets (roles/deploy) : valeurs converties en chaînes
    secrets_db = {}
    for secret in secrets_list or []:
        if isinstance(secret, dict) and 'name' in secret:
            secrets_db[secret['name']] = {
                k: str(v) if v is not None else ''
                for k, v in secret.items()
                if k != 'name'
            }
    return secrets_db


def _desired_env(module, secrets_db):
    # Environnement tel qu'il sera rendu dans le compose : valeurs en chaînes, secrets %CLE% résolus
    module_secrets = secrets_db.get(module.get('name'), {})
    resolved = {}
    for key, value in (module.get('environment') or {}).items():
        if (isinstance(value, str) and value.startswith('%') and value.endswith('%')
                and value[1:-1] in module_secrets):
            resolved[key] = module_secrets[value[1:-1]]
        else:
            # str() reproduit le rendu Jinja du template compose, y compris
            # None -> "None" et True -> "True"
            resolved[key] = str(value)
    return resolved


def _running_env(service):
    container_spec = ((service.get('Spec') or {}).get('TaskTemplate') or {}).get('ContainerSpec') or {}
    env = {}
    for entry in container_spec.get('Env') or []:
        key, _, value = entry.partition('=')
        env[key] = value
    # DEPLOYMENT_ID change à chaque run, il ne doit pas déclencher de redéploiement
    env.pop('DEPLOYMENT_ID', None)
    return env


def _desired_ports(module):
    # Ports tels qu'ils seront publies par le compose rendu
    return {
        (port['published'], port['target'], port['protocol'], port['mode'])
        for port in published_ports(module)
    }


def _running_ports(service):
    endpoint = (service.get('Spec') or {}).get('EndpointSpec') or {}
    running = set()
    for port in endpoint.get('Ports') or []:
        running.add((
            port.get('PublishedPort'),
            port.get('TargetPort'),
            (port.get('Protocol') or 'tcp').lower(),
            (port.get('PublishMode') or 'ingress').lower(),
        ))
    return running


def _format_ports(ports):
    return ', '.join(
        '%s:%s/%s (%s)' % (published, target, protocol, mode)
        for published, target, protocol, mode in sorted(ports, key=lambda p: (p[0] or 0, p[1] or 0))
    ) or 'aucun'


def _desired_routes(module):
    # Routes Traefik telles qu'elles seront rendues dans les labels.
    # `restrict` est inclus : l'activer ne change que des middlewares, mais doit
    # bien provoquer un redeploiement.
    return {(route['name'], route['server_name'], route['port'], bool(route['restrict']))
            for route in module_routes(module)}


def _running_routes(service):
    """Reconstitue les routes Traefik depuis les labels du service en cours."""
    labels = (service.get('Spec') or {}).get('Labels') or {}
    hosts = {}
    ports = {}
    restricted = set()
    for key, value in labels.items():
        parts = key.split('.')
        if key.startswith('traefik.http.routers.') and key.endswith('.rule'):
            name = parts[3]
            # On ne compare que les routers principaux (les -restricted / -http en derivent)
            if name.endswith('-restricted') or name.endswith('-http'):
                continue
            if value.startswith('Host(`') and value.endswith('`)'):
                hosts[name] = value[len('Host(`'):-len('`)')]
        elif key.startswith('traefik.http.routers.') and key.endswith('.middlewares'):
            name = parts[3]
            if ('%s-restrictip' % name) in value:
                restricted.add(name)
        elif key.startswith('traefik.http.services.') and key.endswith('.loadbalancer.server.port'):
            try:
                ports[parts[3]] = int(value)
            except (TypeError, ValueError):
                continue
    return {(name, host, ports[name], name in restricted)
            for name, host in hosts.items() if name in ports}


def _format_routes(routes):
    return ', '.join('%s => %s (port %s%s)'
                     % (host, name, port, ', restreinte' if restrict else '')
                     for name, host, port, restrict in sorted(routes)) or 'aucune'


def _running_image(service):
    container_spec = ((service.get('Spec') or {}).get('TaskTemplate') or {}).get('ContainerSpec') or {}
    return container_spec.get('Image')


def deploy_plan(modules, stack_services, project_name, secrets_list=None):
    """
    Détermine les modules à (re)déployer et la raison pour chacun :
    force_restart, nouveau module, image changée, ports, routes Traefik
    ou environnement modifiés.
    Un module avec enable: false n'est jamais déployé ; s'il tourne déjà,
    son nom est ajouté à to_remove pour que le service soit arrêté.
    Retourne {'modules': [...], 'reasons': [...], 'to_remove': [...]}.
    """
    secrets_db = _build_secrets_db(secrets_list)
    services_by_name = {}
    for service in stack_services or []:
        name = (service.get('Spec') or {}).get('Name')
        if name:
            services_by_name[name] = service

    to_deploy = []
    to_remove = []
    reasons = []
    for module in modules or []:
        if not isinstance(module, dict):
            continue
        module_name = module.get('name')
        service = services_by_name.get('%s_%s' % (project_name, module_name))

        if not module.get('enable', True):
            if service is not None:
                to_remove.append(module_name)
                reasons.append('%s: désactivé (enable: false) -> arrêt du service' % module_name)
            continue

        reason = None
        if module.get('force_restart'):
            reason = 'force_restart'
        elif service is None:
            reason = 'nouveau module'
        elif module.get('image') != _running_image(service):
            reason = 'image changée (%s -> %s)' % (_running_image(service), module.get('image'))
        elif _desired_ports(module) != _running_ports(service):
            reason = 'ports modifiés (avant : %s | après : %s)' % (
                _format_ports(_running_ports(service)), _format_ports(_desired_ports(module)))
        elif _desired_routes(module) != _running_routes(service):
            reason = 'routes Traefik modifiées (avant : %s | après : %s)' % (
                _format_routes(_running_routes(service)), _format_routes(_desired_routes(module)))
        else:
            desired = _desired_env(module, secrets_db)
            running = _running_env(service)
            if desired != running:
                # On ne liste que les clés (jamais les valeurs, potentiellement secrètes)
                changed = sorted(k for k in set(desired) | set(running)
                                 if desired.get(k) != running.get(k))
                reason = 'environnement modifié (%s)' % ', '.join(changed)

        if reason:
            to_deploy.append(module)
            reasons.append('%s: %s' % (module_name, reason))

    return {'modules': to_deploy, 'reasons': reasons, 'to_remove': to_remove}


class FilterModule(object):
    def filters(self):
        return {'deploy_plan': deploy_plan}
