"""Application des versions de modules depuis un fichier dedie (versions.yml).

Le but : ne plus editer les lignes `image:` completes du fichier de deploiement,
mais une seule ligne par module contenant uniquement la version.

    image_registry: ghcr.io        # optionnel (defaut : ghcr.io)
    image_owner: bokkyoon          # optionnel (defaut : github_owner passe par la CI)

    versions:
      evisa-gateway: 1.0.0-20260802133945
      evisa-core: 1.0.0-20260802133803

      # Cas particuliers
      evisa-portaladmin:
        version: 1.0.0-20260802135739
        repository: evisa-evisa-adminportal   # nom d'image != nom du module
      keycloak:
        image: quay.io/keycloak/keycloak:26.0.7   # image complete (autre registre)

Le filtre s'applique aussi bien aux modules qu'aux themes Keycloak
(`keycloak_themes`) : toute liste d'elements portant un `name`.

`versions` accepte aussi la forme liste, pour rester homogene avec `resources` :

    versions:
      - name: evisa-gateway
        version: 1.0.0-20260802133945

L'image finale vaut `{registry}/{owner}/{repository|nom du module}:{version}`.
Un module absent du fichier garde l'`image` declaree dans le fichier de deploiement.
"""

import copy

try:
    from ansible.errors import AnsibleFilterError
    from ansible.utils.display import Display

    _warn = Display().warning
except ImportError:  # pragma: no cover - permet l'import hors runtime Ansible
    class AnsibleFilterError(Exception):
        pass

    def _warn(message):
        print('WARNING: %s' % message)

DEFAULT_REGISTRY = 'ghcr.io'

_VERSION_KEYS = ('version', 'tag')
_REPOSITORY_KEYS = ('repository', 'image_name', 'repo')


def _first_defined(spec, keys):
    for key in keys:
        if spec.get(key) is not None:
            return spec[key]
    return None


def _as_mapping(versions):
    """Accepte `versions` en dict {nom: spec} ou en liste [{name: ..., version: ...}]."""
    if not versions:
        return {}
    if isinstance(versions, dict):
        return dict(versions)
    if isinstance(versions, (list, tuple)):
        mapping = {}
        for entry in versions:
            if not isinstance(entry, dict) or not entry.get('name'):
                raise AnsibleFilterError(
                    "entree de 'versions' invalide : %r (attendu un dict avec 'name')" % (entry,))
            spec = {k: v for k, v in entry.items() if k != 'name'}
            mapping[entry['name']] = spec
        return mapping
    raise AnsibleFilterError(
        "'versions' doit etre un dict ou une liste, recu %s" % type(versions).__name__)


def _build_image(name, spec, registry, owner):
    if isinstance(spec, dict):
        image = spec.get('image')
        if image:
            return str(image), None
        version = _first_defined(spec, _VERSION_KEYS)
        repository = _first_defined(spec, _REPOSITORY_KEYS) or name
        entry_registry = spec.get('registry') or registry
        entry_owner = spec.get('owner') or owner
    else:
        version = spec
        repository = name
        entry_registry = registry
        entry_owner = owner

    if version is None or str(version).strip() == '':
        raise AnsibleFilterError(
            "version manquante pour le module %r dans versions (renseigner 'version' ou 'image')" % name)
    # YAML transforme `1.10` en flottant 1.1 : le tag serait silencieusement faux.
    if isinstance(version, float):
        raise AnsibleFilterError(
            "version du module %r interpretee comme un nombre (%r) : la mettre entre "
            "guillemets dans le fichier de versions (ex. \"1.10\")" % (name, version))
    version = str(version).strip()

    # Une valeur qui contient deja un '/' ou un ':' est traitee comme une image complete
    if '/' in version or ':' in version:
        return version, version.rsplit(':', 1)[-1] if ':' in version else None

    if not entry_owner:
        raise AnsibleFilterError(
            "impossible de construire l'image du module %r : 'image_owner' (ou github_owner) "
            "n'est pas defini" % name)
    registry_prefix = ('%s/' % str(entry_registry).rstrip('/')) if entry_registry else ''
    return '%s%s/%s:%s' % (registry_prefix, entry_owner, repository, version), version


def apply_versions(modules, versions, registry=DEFAULT_REGISTRY, owner=None, strict=False):
    """Renseigne `image` (et `version`) de chaque module a partir du fichier de versions.

    strict=True : echoue si un module n'a ni entree dans `versions` ni `image` declaree.
    """
    mapping = _as_mapping(versions)

    result = []
    for module in copy.deepcopy(modules or []):
        if not isinstance(module, dict):
            continue
        name = module.get('name')
        if name in mapping:
            image, version = _build_image(name, mapping[name], registry, owner)
            module['image'] = image
            if version:
                module['version'] = version
        elif not module.get('image'):
            if strict:
                raise AnsibleFilterError(
                    "module %r : aucune version dans le fichier de versions et aucune 'image' "
                    "dans le fichier de deploiement" % name)
        result.append(module)
    return result


def unknown_versions(versions, known_names):
    """Entrees du fichier de versions qui ne correspondent a aucun module ni theme.
    Un fichier de versions peut couvrir plusieurs environnements : on signale, sans bloquer."""
    mapping = _as_mapping(versions)
    return sorted(set(mapping) - set(known_names or []))


class FilterModule(object):
    def filters(self):
        return {
            'apply_versions': apply_versions,
            'unknown_versions': unknown_versions,
        }
