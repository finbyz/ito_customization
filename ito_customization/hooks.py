app_name = "ito_customization"
app_title = "ITO Customization"
app_publisher = "FinByz Tech Pvt Ltd"
app_description = "ITO Customization"
app_email = "info@finbyz.com"
app_license = "mit"

# Apps
# ------------------

required_apps = ["multi_company_razorpay"]

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "ito_customization",
# 		"logo": "/assets/ito_customization/logo.png",
# 		"title": "ITO Customization",
# 		"route": "/ito_customization",
# 		"has_permission": "ito_customization.api.permission.has_app_permission"
# 	}
# ]
fixtures = [
    {"dt": "Custom Field", "filters": [["module", "in", ["ITO Customization"]]]},
    {"dt": "Property Setter", "filters": [["module", "in", ["ITO Customization"]]]},
    {"dt": "Case Format Settings"},
]

after_migrate = [
    "ito_customization.ito_customization.student_agent_setup.ensure_student_list_agent",
    "ito_customization.ito_customization.omr_agent_setup.ensure_rapid_router",
    "ito_customization.ito_customization.omr_agent_setup.ensure_omr_sheet_agent",
    "ito_customization.ito_customization.book_order_agent_setup.ensure_book_order_agent",
    "ito_customization.ito_customization.registration_agent_setup.ensure_registration_agent",
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
app_include_css = "/assets/ito_customization/css/web_forms_registration.css"
# Not a bundle, so the URL has no hash: Cloudflare caches /assets for a year.
# Bump ?v= whenever one of these files changes, or browsers keep the old copy.
app_include_js = [
	"/assets/ito_customization/js/whatsapp_send_dialog.js?v=2026120806",
	"/assets/ito_customization/js/registration_scan.js?v=2026122901",
]

# Adds frappe.boot.whatsapp_doctypes: the doctypes that get a WhatsApp button (Whatomate Settings).
boot_session = "ito_customization.ito_customization.doc_events.whatsapp_documents.boot_session"

# include js, css files in header of web template
# web_include_css = "/assets/ito_customization/css/ito_customization.css"
# web_include_js = "/assets/ito_customization/js/ito_customization.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "ito_customization/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Lead": "public/js/lead.js",
	"Customer": ["public/js/customer.js", "public/js/customer_bulk_import.js", "public/js/customer_connections.js", "public/js/customer_registration_scan.js"],
	"Sales Partner": "public/js/customer.js",
	"HD Ticket": "public/js/hd_ticket.js",
	"Sales Invoice": "public/js/sales_invoice.js",
	"Case Format Settings": "ito_customization/doctype/case_format_settings/case_format_settings.js",
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
doctype_list_js = {"Customer": "public/js/customer_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "ito_customization/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "ito_customization.utils.jinja_methods",
# 	"filters": "ito_customization.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "ito_customization.install.before_install"
# after_install = "ito_customization.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "ito_customization.uninstall.before_uninstall"
# after_uninstall = "ito_customization.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "ito_customization.utils.before_app_install"
# after_app_install = "ito_customization.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "ito_customization.utils.before_app_uninstall"
# after_app_uninstall = "ito_customization.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "ito_customization.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "ito_customization.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
    "*": {
        "validate": "ito_customization.ito_customization.case_format.apply_case_format",
    },
    "Sales Invoice": {
        "before_validate": "ito_customization.ito_customization.registration_invoice_tax.keep_registration_invoice_tax_free",
        "validate": "ito_customization.ito_customization.registration_invoice_tax.keep_registration_invoice_tax_free",
        "on_submit": "ito_customization.ito_customization.round_two.on_invoice_change",
        "on_cancel": "ito_customization.ito_customization.round_two.on_invoice_change",
        "after_delete": "ito_customization.ito_customization.round_two.on_invoice_change",
    },
    "Payment Entry": {
        "on_submit": "ito_customization.ito_customization.round_two.on_payment_change",
        "on_cancel": "ito_customization.ito_customization.round_two.on_payment_change",
    },
    "Lead": {
        "on_update": "ito_customization.ito_customization.doc_events.lead.on_update",
        "validate": "ito_customization.ito_customization.doc_events.lead.validate_duplicate_lead"
    },
    "Sales Partner": {
        "on_update": "ito_customization.ito_customization.doc_events.sales_partner.after_save"
    },
    "Email Template": {
        "validate": "ito_customization.ito_customization.doc_events.template_checks.check_email_template"
    },
    "Print Format": {
        "validate": "ito_customization.ito_customization.doc_events.template_checks.check_print_format"
    },
    "Item Price": {
        "validate": "ito_customization.ito_customization.doc_events.item_price.validate_item_price"
    },
    "Delivery Note": {
        "validate": "ito_customization.ito_customization.doc_events.delivery_note.validate"
    },
    "HD Customer": {
        "before_naming": "ito_customization.ito_customization.doc_events.hd_customer.set_school_code",
        "validate": "ito_customization.ito_customization.doc_events.hd_customer.set_school_code"
    },
    "Issue": {
        "after_insert": "ito_customization.ito_customization.doc_events.issue.link_to_hd_ticket",
        "on_trash": "ito_customization.ito_customization.doc_events.issue.unlink_from_hd_ticket",
    },
    "Customer": {
        "on_update": [
            "ito_customization.ito_customization.doc_events.customer.sync_teachers",
            "ito_customization.ito_customization.doc_events.customer.sync_school_name",
            "ito_customization.ito_customization.doc_events.customer.sync_school_code",
            "ito_customization.ito_customization.doc_events.customer.sync_token_expiry_with_deadline",
            # "ito_customization.ito_customization.doc_events.hd_customer.sync_school_code_to_hd",
        ],
        "autoname": "ito_customization.ito_customization.doc_events.customer.autoname",
        "validate": "ito_customization.ito_customization.doc_events.customer.validate"
    }

}

# Scheduled Tasks
# ---------------

scheduler_events = {
	"hourly": [
		"ito_customization.ito_customization.whatomate.scheduled_sync",
	],
	"cron": {
		# WhatsApp delivery status (Delivered / Read / Failed) of messages sent in the last 3 days
		"*/5 * * * *": [
			"ito_customization.ito_customization.doc_events.whatsapp_outputs.scheduled_status_refresh",
		],
	},
}

# scheduler_events = {
# 	"all": [
# 		"ito_customization.tasks.all"
# 	],
# 	"daily": [
# 		"ito_customization.tasks.daily"
# 	],
# 	"hourly": [
# 		"ito_customization.tasks.hourly"
# 	],
# 	"weekly": [
# 		"ito_customization.tasks.weekly"
# 	],
# 	"monthly": [
# 		"ito_customization.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "ito_customization.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "ito_customization.custom.task.CustomTaskMixin"
# }

override_doctype_class = {
	"Customer": "ito_customization.ito_customization.override.custom_customer.CustomCustomer",
    "Item": "ito_customization.ito_customization.override.item.CustomItem",
	"LLM": "ito_customization.ito_customization.override.rapid_router_llm.RapidRouterLLM",
}

# Overriding Methods
# ------------------------------
#

override_whitelisted_methods = {
    "erpnext.crm.doctype.lead.lead.make_customer": "ito_customization.ito_customization.doc_events.lead.make_customer"
}

# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "ito_customization.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
override_doctype_dashboards = {
	"Customer": "ito_customization.ito_customization.override.customer_dashboard.get_data"
}

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# Scan records are a log: what was made from them can still be deleted.
ignore_links_on_delete = ["Bulk Scan Page", "School Registration Scan"]

# Request Events
# ----------------
# before_request = ["ito_customization.utils.before_request"]
# after_request = ["ito_customization.utils.after_request"]

# Job Events
# ----------
# before_job = ["ito_customization.utils.before_job"]
# after_job = ["ito_customization.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"ito_customization.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []

update_website_context = "ito_customization.ito_customization.doc_events.web_page.website_redirects.update_website_context"





jinja = {
    "methods": [
        "ito_customization.ito_customization.doc_events.barcode.get_barcode_base64",
        "ito_customization.ito_customization.doc_events.hall_ticket_slot.get_exam_slot_summary",
        "ito_customization.ito_customization.doc_events.little_champ_hall_ticket.get_little_champ_exam_dates",
        "ito_customization.ito_customization.doc_events.chitrakala_hall_ticket.get_chitrakala_hall_ticket_data",
        "ito_customization.ito_customization.doc_events.wof_hall_ticket.get_wof_hall_ticket_data",
        "ito_customization.ito_customization.doc_events.epass.qr_data_uri",
        "ito_customization.ito_customization.doc_events.epass.photo_data_uri",
        "ito_customization.ito_customization.doc_events.event_outputs.event_context",

    ]
}
