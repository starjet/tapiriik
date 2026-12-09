{% load users %}
{% load displayutils %}
tapiriik.StaticURL = "{{ STATIC_URL }}";
tapiriik.SiteVer = "{{ config.siteVer|slice:":7" }}";
tapiriik.ServiceInfo = {{ js_bridge_serviceinfo|safe }}
tapiriik.MinimumSyncInterval = {{ config.minimumSyncInterval }};
{% if user %}tapiriik.User = {
	ConnectedServicesCount: {{ user.ConnectedServices|length }},
	ID: "{{ user|dict_get:'_id' }}",
	Timezone: "{{ user|dict_get:'Timezone' }}",
	Substitute: {{ user.Substitute|lower }},
	AutoSyncActive: {% if config.local_archive %}true{% else %}{{ user|has_active_payment|lower }}{% endif %},
	Config: {{ user.Config|json|safe }}
};
{% endif %}