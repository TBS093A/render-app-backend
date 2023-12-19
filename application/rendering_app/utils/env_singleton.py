import os


class EnvSingleton:
    def __init__(self):
        self.jenkins_url = os.environ["JENKINS_URL"]
        self.jenkins_user = os.environ["JENKINS_USER"]
        self.jenkins_token = os.environ["JENKINS_TOKEN"]

    def get_jenkins_url(self):
        return self.jenkins_url

    def get_jenkins_user(self):
        return self.jenkins_user

    def get_jenkins_token(self):
        return self.jenkins_token


env_singleton = EnvSingleton()
