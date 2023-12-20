import requests

from utils.env_singleton import env_singleton


class AbstractJenkins:
    def __init__(self):
        self.url = env_singleton.get_jenkins_url()
        self.user = env_singleton.get_jenkins_user()
        self.token = env_singleton.get_jenkins_token()
