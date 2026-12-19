"""Normalisation des ports des modules pour les templates docker-compose (Swarm + Traefik).

Formats acceptes dans deployment.yml / resources.yml :

    # Forme historique (toujours supportee, un seul port publie)
    external_port: 8080
    internal_port: 3000
    server_name: app.example.com      # routage Traefik vers internal_port

    # Nouvelle forme : autant de ports que necessaire
    ports:
      - "8080:3000"          # publie sur l'hote : publie:conteneur
      - "8081:3001/udp"      # avec protocole (tcp par defaut)
      - 9090                 # publie == conteneur
      - external: 8082       # forme longue (alias : published, host)
        internal: 3002       # (alias : target, container)
        protocol: tcp        # defaut : tcp
        mode: ingress        # defaut : ingress (ou host)
      - internal: 9000       # PAS de cle external -> non publie sur l'hote,
        server_name: admin.example.com   # simplement expose et route par Traefik

Regle de publication : une entree est publiee sur l'hote uniquement si elle
porte une cle `external` (ou la forme courte "publie:conteneur" / un entier seul).
Une entree avec seulement `internal` est exposee au reseau overlay et routable
par Traefik, sans occuper de port sur l'hote.

Routage Traefik : `server_name` au niveau du module route vers le port cible
principal (`internal_port`). `server_name` sur une entree de `ports` cree un
service + un router Traefik dedies pour ce port. Options par route :
`internal_entrypoint`, `restrict`, `restrict_paths`, `restrict_source_range`,
`redirects`, `redirect_hosts`, `middlewares`, `middlewares_except_internal`, et `name` pour choisir
le suffixe du router (par defaut le numero du port conteneur).

    restrict: true          -> toute la route est limitee aux reseaux internes
    restrict_paths: [...]   -> seuls ces chemins sont limites
    restrict_source_range   -> plages autorisees (defaut : RFC1918)
    redirects:              -> redirections temporaires (302) vers une autre adresse
      - name: sso                         # suffixe du router, unique sur la route
        rule: "PathPrefix(`/app`)"        # regle Traefik, combinee avec Host(...)
        to: https://auth.example.com/login
        except_internal: true             # defaut false : sources de
                                          # restrict_source_range non redirigees
    redirect_hosts:         -> domaines secondaires redirigés en permanence (301)
      - www.example.com                   # vers https://<server_name>, chemin et
                                          # query string conservés (HTTP et HTTPS)
    middlewares:            -> middlewares Traefik ajoutes au router principal
      - auth-gate@swarm                   # declares ailleurs (ex. `extra_labels`)
    middlewares_except_internal: true     # defaut false : les sources de
                                          # restrict_source_range passent sans eux
"""

try:
    from ansible.errors import AnsibleFilterError
except ImportError:  # pragma: no cover - permet l'import hors runtime Ansible
    class AnsibleFilterError(Exception):
        pass

DEFAULT_PROTOCOL = 'tcp'
DEFAULT_MODE = 'ingress'
DEFAULT_INTERNAL_PORT = 80

VALID_PROTOCOLS = ('tcp', 'udp', 'sctp')
VALID_MODES = ('ingress', 'host')

_EXTERNAL_KEYS = ('external', 'published', 'host', 'external_port', 'published_port')
_INTERNAL_KEYS = ('internal', 'target', 'container', 'internal_port', 'target_port')

_ROUTE_KEYS = ('server_name', 'internal_entrypoint', 'restrict', 'restrict_paths',
               'restrict_source_range', 'redirects', 'redirect_hosts', 'middlewares',
               'middlewares_except_internal', 'name')


def _to_port(value, spec, label):
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        raise AnsibleFilterError(
            "port %s invalide dans %r : %r n'est pas un entier" % (label, spec, value))
    if not 1 <= port <= 65535:
        raise AnsibleFilterError(
            "port %s hors plage 1-65535 dans %r : %s" % (label, spec, port))
    return port


def _check_protocol(protocol, spec):
    protocol = str(protocol).strip().lower()
    if protocol not in VALID_PROTOCOLS:
        raise AnsibleFilterError(
            "protocole %r non supporte dans %r (attendu : %s)"
            % (protocol, spec, ', '.join(VALID_PROTOCOLS)))
    return protocol


def _check_mode(mode, spec):
    mode = str(mode).strip().lower()
    if mode not in VALID_MODES:
        raise AnsibleFilterError(
            "mode %r non supporte dans %r (attendu : %s)"
            % (mode, spec, ', '.join(VALID_MODES)))
    return mode


def _entry(published, target, protocol, mode, spec=None):
    entry = {'published': published, 'target': target,
             'protocol': protocol, 'mode': mode}
    for key in _ROUTE_KEYS:
        entry[key] = spec.get(key) if isinstance(spec, dict) else None
    return entry


def _parse_string(spec):
    text = str(spec).strip()
    protocol = DEFAULT_PROTOCOL
    if '/' in text:
        text, _, protocol = text.partition('/')
    parts = text.split(':')
    if len(parts) == 1:
        published = target = parts[0]
    elif len(parts) == 2:
        published, target = parts
    else:
        raise AnsibleFilterError(
            "port %r non supporte : utiliser \"publie:conteneur\" "
            "(le binding sur une IP hote n'existe pas en mode Swarm ingress)" % spec)
    return _entry(_to_port(published, spec, 'publie'),
                  _to_port(target, spec, 'conteneur'),
                  _check_protocol(protocol, spec),
                  DEFAULT_MODE)


def _first_defined(spec, keys):
    for key in keys:
        if spec.get(key) is not None:
            return spec[key]
    return None


def _parse_mapping(spec):
    published = _first_defined(spec, _EXTERNAL_KEYS)
    target = _first_defined(spec, _INTERNAL_KEYS)
    if published is None and target is None:
        raise AnsibleFilterError(
            "port %r incomplet : renseigner au moins 'external' ou 'internal'" % spec)
    if target is None:
        target = published
    return _entry(_to_port(published, spec, 'publie') if published is not None else None,
                  _to_port(target, spec, 'conteneur'),
                  _check_protocol(spec.get('protocol', DEFAULT_PROTOCOL), spec),
                  _check_mode(spec.get('mode', DEFAULT_MODE), spec),
                  spec)


def _parse(spec):
    if isinstance(spec, dict):
        return _parse_mapping(spec)
    if isinstance(spec, bool):
        raise AnsibleFilterError("port %r invalide : booleen inattendu" % spec)
    return _parse_string(spec)


def normalize_ports(module):
    """Toutes les entrees de ports du module, publiees ou non, sous forme
    normalisee : {'published': int|None, 'target': int, 'protocol', 'mode', + cles de routage}."""
    if not isinstance(module, dict):
        return []

    raw_specs = []
    if module.get('external_port') is not None:
        raw_specs.append({
            'external': module.get('external_port'),
            'internal': module.get('internal_port', DEFAULT_INTERNAL_PORT),
        })

    declared = module.get('ports')
    if declared is None:
        declared = []
    elif isinstance(declared, (str, int, dict)):
        declared = [declared]
    elif not isinstance(declared, (list, tuple)):
        raise AnsibleFilterError(
            "'ports' du module %r doit etre une liste, recu %s"
            % (module.get('name'), type(declared).__name__))
    raw_specs.extend(declared)

    normalized = []
    seen = {}
    for spec in raw_specs:
        entry = _parse(spec)
        if entry['published'] is None:
            normalized.append(entry)
            continue
        key = (entry['published'], entry['protocol'])
        if key in seen:
            if seen[key]['target'] != entry['target']:
                raise AnsibleFilterError(
                    "conflit de ports sur le module %r : le port publie %s/%s est declare "
                    "deux fois avec des cibles differentes (%s et %s)"
                    % (module.get('name'), entry['published'], entry['protocol'],
                       seen[key]['target'], entry['target']))
            continue
        seen[key] = entry
        normalized.append(entry)
    return normalized


def published_ports(module):
    """Uniquement les ports publies sur l'hote (bloc `ports:` du compose)."""
    return [port for port in normalize_ports(module) if port['published'] is not None]


def module_ports(module):
    """Filtre Jinja : ports publies normalises (syntaxe longue compose)."""
    return published_ports(module)


def module_service_port(module):
    """Port conteneur principal, cible de Traefik / des upstreams nginx :
    `internal_port` s'il est defini, sinon la cible de la premiere entree."""
    if isinstance(module, dict) and module.get('internal_port') is not None:
        return _to_port(module['internal_port'], module.get('name'), 'conteneur')
    ports = normalize_ports(module)
    if ports:
        return ports[0]['target']
    return DEFAULT_INTERNAL_PORT


def module_expose_ports(module):
    """Ports conteneur a declarer dans `expose:` (sans doublon, ordre conserve)."""
    exposed = []
    for port in normalize_ports(module):
        if port['target'] not in exposed:
            exposed.append(port['target'])
    if isinstance(module, dict) and module.get('internal_port') is not None:
        internal = _to_port(module['internal_port'], module.get('name'), 'conteneur')
        if internal not in exposed:
            exposed.append(internal)
    return exposed or [DEFAULT_INTERNAL_PORT]


def _redirects(route_name, source):
    redirects = []
    names = set()
    for spec in source.get('redirects') or []:
        if not isinstance(spec, dict) or not all(spec.get(key) for key in ('name', 'rule', 'to')):
            raise AnsibleFilterError(
                "redirection invalide sur la route %r : 'name', 'rule' et 'to' sont obligatoires (%r)"
                % (route_name, spec))
        if spec['name'] in names:
            raise AnsibleFilterError(
                "redirection %r declaree deux fois sur la route %r" % (spec['name'], route_name))
        names.add(spec['name'])
        redirects.append({
            'name': str(spec['name']),
            'rule': str(spec['rule']),
            'to': str(spec['to']),
            'except_internal': bool(spec.get('except_internal') or False),
        })
    return redirects


def _middlewares(route_name, source):
    declared = source.get('middlewares') or []
    if isinstance(declared, str):
        declared = [declared]
    if not isinstance(declared, (list, tuple)) or not all(
            isinstance(m, str) and m.strip() and ',' not in m for m in declared):
        raise AnsibleFilterError(
            "middlewares invalides sur la route %r : liste de noms Traefik attendue (%r)"
            % (route_name, declared))
    return [m.strip() for m in declared]


def _redirect_hosts(route_name, server_name, source):
    declared = source.get('redirect_hosts') or []
    if isinstance(declared, str):
        declared = [declared]
    if not isinstance(declared, (list, tuple)) or not all(
            isinstance(h, str) and h.strip() and '`' not in h and ',' not in h for h in declared):
        raise AnsibleFilterError(
            "redirect_hosts invalides sur la route %r : liste de noms de domaine attendue (%r)"
            % (route_name, declared))
    hosts = []
    for host in (h.strip() for h in declared):
        if host == str(server_name):
            raise AnsibleFilterError(
                "redirect_hosts de la route %r : %r est deja le server_name (boucle de redirection)"
                % (route_name, host))
        if host not in hosts:
            hosts.append(host)
    return hosts


def _route(name, server_name, port, source):
    # `restrict: true` restreint toute la route ; `restrict_paths` ne restreint
    # que les chemins listes (routeur dedie, plus prioritaire).
    restrict_all = bool(source.get('restrict') or False)
    source_range = source.get('restrict_source_range') or '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16'
    return {
        'name': name,
        'server_name': str(server_name),
        'port': port,
        'internal_entrypoint': bool(source.get('internal_entrypoint') or False),
        'restrict': restrict_all,
        'restrict_paths': [] if restrict_all else (source.get('restrict_paths') or []),
        'restrict_source_range': source_range,
        'internal_ranges': [r.strip() for r in source_range.split(',') if r.strip()],
        'redirects': _redirects(name, source),
        'redirect_hosts': _redirect_hosts(name, server_name, source),
        'middlewares': _middlewares(name, source),
        'middlewares_except_internal': bool(source.get('middlewares_except_internal') or False),
    }


def module_routes(module):
    """Routes Traefik du module : une par `server_name` declare.

    - `server_name` au niveau du module -> router/service nommes comme le module
      (noms inchanges par rapport au comportement historique), cible
      `module_service_port`.
    - `server_name` sur une entree de `ports` -> router/service dedies,
      nommes `<module>-<name|port conteneur>`.
    """
    if not isinstance(module, dict):
        return []

    module_name = module.get('name')
    routes = []
    used_names = set()

    if module.get('server_name'):
        route = _route(module_name, module['server_name'],
                       module_service_port(module), module)
        routes.append(route)
        used_names.add(route['name'])

    for entry in normalize_ports(module):
        if not entry.get('server_name'):
            continue
        suffix = entry.get('name') or entry['target']
        name = '%s-%s' % (module_name, suffix)
        if name in used_names:
            raise AnsibleFilterError(
                "route Traefik en double sur le module %r : %r est declare deux fois "
                "(utiliser 'name' sur l'entree de ports pour la distinguer)"
                % (module_name, name))
        used_names.add(name)
        routes.append(_route(name, entry['server_name'], entry['target'], entry))

    return routes


class FilterModule(object):
    def filters(self):
        return {
            'module_ports': module_ports,
            'module_service_port': module_service_port,
            'module_expose_ports': module_expose_ports,
            'module_routes': module_routes,
        }
