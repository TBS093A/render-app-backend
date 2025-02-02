def execute_commands(commands, os_name, recommended_os) {
    if("${os_name}" == "linux") {
        if("${recommended_os}" == "only_linux" || "${recommended_os}" == "all_distros") {
            sh "${commands}"
        }
    }
    if("${os_name}" == "windows") {
        if("${recommended_os}" == "only_windows" || "${recommended_os}" == "all_distros") {
            powershell "${commands}"
        }
    }
}

def delete_directory(directory, os_name) {
    execute_commands(
        """
            if [ -d "./${directory}" ]
            then
                rm -r ./${directory};
            fi
        """,
        "${os_name}",
        "only_linux"
    )
    execute_commands(
        """
            if(Test-Path -Path .\\${directory}\\) {
                Remove-Item -Force -Recurse -Path .\\${directory}\\
            }
        """,
        "${os_name}",
        "only_windows"
    )
}

def setup_ubuntu_container_environment(CONTAINER_NAME, JENKINS_AGENT_WORKDIR, JENKINS_REPO_DIR) {

    echo """
        Setup ${CONTAINER_NAME} Container Environment
    """

    try {

        sh """
            getent group
        """

        sh """
            getent passwd
        """

        sh """
            if [ \$(getent group | grep ${JENKINS_GROUP_ID}) ]; then
                groupdel -f \$(getent passwd | grep ${JENKINS_USER_ID} | cut -d: -f1);
                groupadd -g ${JENKINS_GROUP_ID} jenkins;
            else
                groupadd -g ${JENKINS_GROUP_ID} jenkins;
            fi
        """

        sh """
            if [ \$(getent passwd | grep ${JENKINS_USER_ID}) ]; then
                userdel \$(getent passwd | grep ${JENKINS_USER_ID} | cut -d: -f1);
                useradd -u ${JENKINS_USER_ID} -g ${JENKINS_GROUP_ID} jenkins;
            else
                useradd -u ${JENKINS_USER_ID} -g ${JENKINS_GROUP_ID} jenkins;
            fi
        """

        sh """
            if [ ! -d ${JENKINS_REPO_DIR} ]; then
                mkdir -p ${JENKINS_REPO_DIR};
            fi
        """

        sh """
            chown jenkins:jenkins -R ${JENKINS_AGENT_WORKDIR};
        """

    } catch(error) {

        throw(error)
    }
}

def setup_alpine_container_environment(CONTAINER_NAME, JENKINS_AGENT_WORKDIR, JENKINS_REPO_DIR) {

    echo """
        Setup ${CONTAINER_NAME} Container Environment
    """

    try {

        sh """
            getent group
        """

        sh """
            getent passwd
        """

        sh """
            if [ \$(getent group | grep ${JENKINS_GROUP_ID}) ]; then
                delgroup -f \$(getent passwd | grep ${JENKINS_USER_ID} | cut -d: -f1);
                addgroup -g ${JENKINS_GROUP_ID} jenkins;
            else
                addgroup -g ${JENKINS_GROUP_ID} jenkins;
            fi
        """

        sh """
            if [ \$(getent passwd | grep ${JENKINS_USER_ID}) ]; then
                deluser \$(getent passwd | grep ${JENKINS_USER_ID} | cut -d: -f1);
                adduser -G jenkins -u ${JENKINS_USER_ID} jenkins -D;
            else
                adduser -G jenkins -u ${JENKINS_USER_ID} jenkins -D;
            fi
        """

        sh """
            if [ ! -d ${JENKINS_REPO_DIR} ]; then
                mkdir -p ${JENKINS_REPO_DIR};
            fi
        """

        sh """
            chown jenkins:jenkins -R ${JENKINS_AGENT_WORKDIR};
        """

    } catch(error) {

        throw(error)
    }
}

def fetch_git_repository(APPLICATION_NAME, JENKINS_REPO_DIR, DATA_SOURCE_BRANCH, DATA_SOURCE_URL) {

    echo """
        Fetch ${APPLICATION_NAME}
    """

    try {

        sh """
            git config --global --add safe.directory '*';
        """

        dir("${JENKINS_REPO_DIR}") {

            // sh """
            //     rm -rf . .*
            // """

            git credentialsId: 'git-gitea-tbs093a',
                branch: "${DATA_SOURCE_BRANCH}",
                url: "${DATA_SOURCE_URL}"

            sh """
                ls -la
            """
        }

    } catch(error) {

        throw(error)
    }
}

def build_statics(IMAGE_NAME, DOCKERFILE_PATH, DOCKERFILE_NAME, DOCKER_VOLUME) {

    echo """
        Build Statics In ${IMAGE_NAME}
    """

    try {

        dir("${DOCKERFILE_PATH}") {

            sh """
                docker build -f ${DOCKERFILE_NAME} -t ${IMAGE_NAME}:latest .
            """

            sh """
                docker run -v ${DOCKER_VOLUME} ${IMAGE_NAME}:latest
            """

        }
    } catch(error) {

        throw(error)
    }
}

def build_and_push_docker_image(IMAGE_NAME, IMAGE_VERSION, DOCKERFILE_PATH, DOCKERFILE_NAME, DOCKERHUB_REGISTRY_CREDENTIALS_ID) {

    echo """
        Build & Push ${IMAGE_NAME}
    """

    try {

        withCredentials(
            [
                usernamePassword(
                    credentialsId: "${DOCKERHUB_REGISTRY_CREDENTIALS_ID}",
                    passwordVariable: 'DOCKERHUB_PASSWORD',
                    usernameVariable: 'DOCKERHUB_LOGIN'
                )
            ]
        ) {

            dir("${DOCKERFILE_PATH}") {

                sh """
                    docker build -f ${DOCKERFILE_NAME} -t ${DOCKERHUB_LOGIN}/${IMAGE_NAME}:latest -t ${DOCKERHUB_LOGIN}/${IMAGE_NAME}:${IMAGE_VERSION} .
                """

                sh """
                    echo '${DOCKERHUB_PASSWORD}' | docker login --username ${DOCKERHUB_LOGIN} --password-stdin
                    docker push ${DOCKERHUB_LOGIN}/${IMAGE_NAME}:latest;
                    docker push ${DOCKERHUB_LOGIN}/${IMAGE_NAME}:${IMAGE_VERSION};
                """
            }
        }
    } catch(error) {

        throw(error)
    }
}

def clean_node(NODE_NAME) {

    echo """
        Cleaning Node: ${NODE_NAME}
    """

    try {

        sh """
            docker system prune --volumes --force
        """
    } catch(error) {

        throw(error)
    }
}

def deploy_with_helm_chart(KUBECONFIG_ID, POSTGRES_CREDENTIALS_ID, DOCKERHUB_REGISTRY_CREDENTIALS_ID, JENKINS_REPO_HELM_DIR, BACKEND_RENDER_IMAGE_NAME, BACKEND_AUTH_IMAGE_NAME, FRONTEND_IMAGE_NAME, VARS) {

    echo """
        Deploy X-GPU On K8S Using Helm Charts
    """

    try {

        withCredentials(
            [
                file(
                    credentialsId: "${KUBECONFIG_ID}",
                    variable: "KUBECONFIG_FILE_CONTENT"
                ),
                usernamePassword(
                    credentialsId: "${POSTGRES_CREDENTIALS_ID}",
                    passwordVariable: 'POSTGRES_PASSWORD',
                    usernameVariable: 'POSTGRES_USERNAME'
                ),
                usernamePassword(
                    credentialsId: "${DOCKERHUB_REGISTRY_CREDENTIALS_ID}",
                    passwordVariable: 'DOCKERHUB_PASSWORD',
                    usernameVariable: 'DOCKERHUB_LOGIN'
                )
            ]
        ) {

            dir("${JENKINS_REPO_HELM_DIR}") {

                //sh """
                //    echo "${KUBECONFIG_FILE_CONTENT}" >> /home/jenkins/.kube/config;
                //"""

                sh '''
                    export KUBECONFIG="/home/jenkins/.kube/config";

                    if [[ "$(helm list)" == *"x-gpu"* ]]; then

                        helm upgrade x-gpu \
                            --debug \
                            -f values.yaml \
                            --set image.backend-render.repository=''' + DOCKERHUB_LOGIN + '''/''' + BACKEND_RENDER_IMAGE_NAME + ''' \
                            --set image.backend-auth.repository=''' + DOCKERHUB_LOGIN + '''/''' + BACKEND_AUTH_IMAGE_NAME + ''' \
                            --set image.frontend.repository=''' + DOCKERHUB_LOGIN + '''/''' + FRONTEND_IMAGE_NAME + ''' \
                            ''' + VARS + ''' \
                            --set databases.postgresql.user=''' + POSTGRES_USERNAME + ''' \
                            --set databases.postgresql.password=''' + POSTGRES_PASSWORD + ''' \
                            ./;

                    else

                        helm install x-gpu \
                            --debug \
                            -f values.yaml \
                            --set image.backend-render.repository=''' + DOCKERHUB_LOGIN + '''/''' + BACKEND_RENDER_IMAGE_NAME + ''' \
                            --set image.backend-auth.repository=''' + DOCKERHUB_LOGIN + '''/''' + BACKEND_AUTH_IMAGE_NAME + ''' \
                            --set image.frontend.repository=''' + DOCKERHUB_LOGIN + '''/''' + FRONTEND_IMAGE_NAME + ''' \
                            ''' + VARS + ''' \
                            --set databases.postgresql.user=''' + POSTGRES_USERNAME + ''' \
                            --set databases.postgresql.password=''' + POSTGRES_PASSWORD + ''' \
                            ./;
                    fi
                '''
            }
        }
    } catch(error) {

        throw(error)
    }
}


pipeline {

    agent {

        node {

            label "docker-builder && linux"

        }
    }

    environment {

        OS_NAME = ""

        NGINX_DIR = '/usr/share/nginx'
        NGINX_CONTENT_DIR = "${NGINX_DIR}/html/"

        NGINX_USER_ID = 1001
        NGINX_GROUP_ID = 1001

        JENKINS_REPO_FRONTEND_DIR = "${WORKSPACE}/render.app.frontend"
        JENKINS_REPO_BACKEND_DIR = "${WORKSPACE}/render.app.backend"
        JENKINS_REPO_HELM_DIR = "${WORKSPACE}/render.app.helm.charts"

        GIT_REPO_FRONTEND_URL = "https://git.00x097.com/tbs093a/render.app.frontend.git"
        GIT_REPO_BACKEND_URL = "https://git.00x097.com/tbs093a/render.app.backend.git"
        GIT_REPO_HELM_URL = "https://git.00x097.com/tbs093a/render.app.helm.charts.git"

        JENKINS_USER_ID = 1000
        JENKINS_GROUP_ID = 1000

        NPM_LOGS_DIR = "/root/.npm/_logs"
    }

    triggers {

        GenericTrigger(

            genericVariables: [
                [
                    key: 'DEPLOY_ONLY',
                    value: '$.DEPLOY_ONLY'
                ],
                [
                    key: 'BACKEND_SOURCE_BRANCH',
                    value: '$.BACKEND_SOURCE_BRANCH'
                ],
                [
                    key: 'FRONTEND_SOURCE_BRANCH',
                    value: '$.FRONTEND_SOURCE_BRANCH'
                ],
                [
                    key: 'HELM_CHARTS_SOURCE_BRANCH',
                    value: '$.HELM_CHARTS_SOURCE_BRANCH'
                ],
                [
                    key: 'BACKEND_RENDER_VERSION',
                    value: '$.BACKEND_RENDER_VERSION'
                ],
                [
                    key: 'BACKEND_AUTH_VERSION',
                    value: '$.BACKEND_AUTH_VERSION'
                ],
                [
                    key: 'FRONTEND_VERSION',
                    value: '$.FRONTEND_VERSION'
                ],
                [
                    key: 'BACKEND_RENDER_DOMAIN',
                    value: '$.BACKEND_RENDER_DOMAIN'
                ],
                [
                    key: 'BACKEND_AUTH_DOMAIN',
                    value: '$.BACKEND_AUTH_DOMAIN'
                ],
                [
                    key: 'FRONTEND_DOMAIN',
                    value: '$.FRONTEND_DOMAIN'
                ],
                [
                    key: 'BACKEND_RENDER_IMAGE_NAME',
                    value: '$.BACKEND_RENDER_IMAGE_NAME'
                ],
                [
                    key: 'BACKEND_AUTH_IMAGE_NAME',
                    value: '$.BACKEND_AUTH_IMAGE_NAME'
                ],
                [
                    key: 'FRONTEND_IMAGE_NAME',
                    value: '$.FRONTEND_IMAGE_NAME'
                ],
                [
                    key: 'POSTGRES_HOST',
                    value: '$.POSTGRES_HOST'
                ],
                [
                    key: 'POSTGRES_PORT',
                    value: '$.POSTGRES_PORT'
                ],
                [
                    key: 'POSTGRES_DATABASE',
                    value: '$.POSTGRES_DATABASE'
                ],
                [
                    key: 'POSTGRES_CREDENTIALS_ID',
                    value: '$.POSTGRES_CREDENTIALS_ID'
                ],
                [
                    key: 'DOCKERHUB_REGISTRY_CREDENTIALS_ID',
                    value: '$.DOCKERHUB_REGISTRY_CREDENTIALS_ID'
                ],
                [
                    key: 'KUBECONFIG_ID',
                    value: '$.KUBECONFIG_ID'
                ]
            ],
            token: '9f48d1c3-b839-4f01-b946-89026be6cec2'
        )
    }

    stages {

        stage('Setup Parameters') {

            steps {

                script {

                    if ("${NODE_NAME}".contains("windows")) {
                        OS_NAME = "windows"
                    } else {
                        OS_NAME = "linux"
                    }

                    properties([
                        parameters([
                            booleanParam(
                                defaultValue: false,
                                description: 'enable if you want <b>skip build operation</b> and <b>deploy particular backend / frontend version</b> of x-gpu application',
                                name: 'DEPLOY_ONLY'
                            ),
                            string(
                                defaultValue: 'feat/microservices',
                                description: 'specify <b>backend source branch</b> for fetch & integrate backend application',
                                name: 'BACKEND_SOURCE_BRANCH'
                            ),
                            string(
                                defaultValue: 'feat/x_gpu/new_version',
                                description: 'specify <b>frontend source branch</b> for fetch & integrate frontend application',
                                name: 'FRONTEND_SOURCE_BRANCH'
                            ),
                            string(
                                defaultValue: 'master',
                                description: 'specify <b>helm charts source branch</b> for fetch & integrate new helm release',
                                name: 'HELM_CHARTS_SOURCE_BRANCH'
                            ),
                            string(
                                defaultValue: '0.0.1',
                                description: 'specify <b>backend render version</b> for define name / id of builded backend render application version',
                                name: 'BACKEND_RENDER_VERSION'
                            ),
                            string(
                                defaultValue: '0.0.1',
                                description: 'specify <b>backend auth version</b> for define name / id of builded backend auth application version',
                                name: 'BACKEND_AUTH_VERSION'
                            ),
                            string(
                                defaultValue: '0.0.1',
                                description: 'specify <b>frontend version</b> for define name / id of builded frontend application version',
                                name: 'FRONTEND_VERSION'
                            ),
                            string(
                                defaultValue: 'x-gpu.backend.render.net',
                                description: 'specify <b>backend FQDN domain address</b> where Logic application will be shared',
                                name: 'BACKEND_RENDER_DOMAIN'
                            ),
                            string(
                                defaultValue: 'x-gpu.backend.auth.net',
                                description: 'specify <b>backend FQDN domain address</b> where Logic application will be shared',
                                name: 'BACKEND_AUTH_DOMAIN'
                            ),
                            string(
                                defaultValue: 'x-gpu.net',
                                description: 'specify <b>frontend FQDN domain address</b> where GUI application will be shared',
                                name: 'FRONTEND_DOMAIN'
                            ),
                            string(
                                defaultValue: 'x-gpu-backend-render',
                                description: 'specify <b>backend render docker image name (tag)</b> which defines DockerHub repository tag',
                                name: 'BACKEND_RENDER_IMAGE_NAME'
                            ),
                            string(
                                defaultValue: 'x-gpu-backend-auth',
                                description: 'specify <b>backend auth docker image name (tag)</b> which defines DockerHub repository tag',
                                name: 'BACKEND_AUTH_IMAGE_NAME'
                            ),
                            string(
                                defaultValue: 'x-gpu-frontend',
                                description: 'specify <b>frontend docker image name (tag)</b> which defines DockerHub repository tag',
                                name: 'FRONTEND_IMAGE_NAME'
                            ),
                            string(
                                defaultValue: 'postgresql.default.svc.cluster.local',
                                description: 'specify <b>postgresql host</b> inside k8s cluster (as a service DNS) or external service address with https protocol',
                                name: 'POSTGRES_HOST'
                            ),
                            string(
                                defaultValue: '5432',
                                description: 'specify <b>postgresql port</b>',
                                name: 'POSTGRES_PORT'
                            ),
                            string(
                                defaultValue: 'xgpu',
                                description: 'specify <b>postgresql database name</b>',
                                name: 'POSTGRES_DATABASE'
                            ),
                            string(
                                defaultValue: 'k8s_postgresql_xgpu_credentials',
                                description: 'specify <b>postgresql credentials ID</b> defined in jenkins secrets',
                                name: 'POSTGRES_CREDENTIALS_ID'
                            ),
                            string(
                                defaultValue: 'dockerhub-00x097',
                                description: 'specify <b>DockerHub Registry Credentials ID</b> for store new-builded docker images in DockerHub Registry',
                                name: 'DOCKERHUB_REGISTRY_CREDENTIALS_ID'
                            ),
                            string(
                                defaultValue: 'hetzner.ubuntu.cluster.kubernetes-admin.kube',
                                description: 'specify <b>kubeconfig ID</b> for choose K8S cluster to deploy applications',
                                name: 'KUBECONFIG_ID'
                            )
                        ])
                    ])
                }
            }
        }

        stage('Fetch Repositories') {

            steps {

                script {

                    parallel(

                        frontend: {

                            if("${DEPLOY_ONLY}" == "false") {

                                fetch_git_repository(
                                    "x-gpu frontend (on VM - ${NODE_NAME})",
                                    "${JENKINS_REPO_FRONTEND_DIR}",
                                    "${FRONTEND_SOURCE_BRANCH}",
                                    "${GIT_REPO_FRONTEND_URL}"
                                )
                            }
                        },
                        backend: {

                            if("${DEPLOY_ONLY}" == "false") {

                                fetch_git_repository(
                                    "x-gpu backend auth (on VM - ${NODE_NAME})",
                                    "${JENKINS_REPO_BACKEND_DIR}",
                                    "${BACKEND_SOURCE_BRANCH}",
                                    "${GIT_REPO_BACKEND_URL}"
                                )

                                fetch_git_repository(
                                    "x-gpu backend render (on VM - ${NODE_NAME})",
                                    "${JENKINS_REPO_BACKEND_DIR}",
                                    "${BACKEND_SOURCE_BRANCH}",
                                    "${GIT_REPO_BACKEND_URL}"
                                )
                            }
                        },
                        helm: {

                            fetch_git_repository(
                                "x-gpu helm charts (on K8S/POD)",
                                "${JENKINS_REPO_HELM_DIR}",
                                "${HELM_CHARTS_SOURCE_BRANCH}",
                                "${GIT_REPO_HELM_URL}"
                            )
                        }
                    )
                }
            }
        }

        stage('Build & Push Docker Images') {

            when {

                expression {

                    "${DEPLOY_ONLY}" == "false"
                }
            }

            steps {

                parallel(

                    frontend: {

                        build_statics(
                            "${FRONTEND_IMAGE_NAME}-nodejs-builder",
                            "${JENKINS_REPO_FRONTEND_DIR}",
                            "Dockerfile.nodejs",
                            "./public:/app/public"
                        )

                        build_and_push_docker_image(
                            "${FRONTEND_IMAGE_NAME}",
                            "${FRONTEND_VERSION}",
                            "${JENKINS_REPO_FRONTEND_DIR}",
                            "Dockerfile.nginx",
                            "${DOCKERHUB_REGISTRY_CREDENTIALS_ID}"
                        )
                    },

                    // backend_auth: {

                    //     build_and_push_docker_image(
                    //         "${BACKEND_AUTH_IMAGE_NAME}",
                    //         "${BACKEND_AUTH_VERSION}",
                    //         "${JENKINS_REPO_BACKEND_DIR}/application/auth_app",
                    //         "Dockerfile",
                    //         "${DOCKERHUB_REGISTRY_CREDENTIALS_ID}"
                    //     )
                    // },

                    backend_render: {

                        build_and_push_docker_image(
                            "${BACKEND_RENDER_IMAGE_NAME}",
                            "${BACKEND_RENDER_VERSION}",
                            "${JENKINS_REPO_BACKEND_DIR}/application/render_app",
                            "Dockerfile",
                            "${DOCKERHUB_REGISTRY_CREDENTIALS_ID}"
                        )
                    }
                )
            }
        }

        stage('Clean Node') {

            when {

                expression {

                    "${DEPLOY_ONLY}" == "false"
                }
            }

            steps {

                script {

                    clean_node(
                        "${NODE_NAME}"
                    )
                }
            }
        }

        stage('Deploy Helm Chart') {

            steps {

                script {

                    deploy_with_helm_chart(
                        "${KUBECONFIG_ID}",
                        "${POSTGRES_CREDENTIALS_ID}",
                        "${DOCKERHUB_REGISTRY_CREDENTIALS_ID}",
                        "${JENKINS_REPO_HELM_DIR}",
                        "${BACKEND_RENDER_IMAGE_NAME}",
                        "${BACKEND_AUTH_IMAGE_NAME}",
                        "${FRONTEND_IMAGE_NAME}",
                        """--set nameOverride="x-gpu" \
                           --set fullnameOverride="x-gpu" \
                           --set image.backend-auth.tag=${BACKEND_AUTH_VERSION} \
                           --set image.backend-render.tag=${BACKEND_AUTH_VERSION} \
                           --set image.frontend.tag=${FRONTEND_VERSION} \
                           --set ingress.backend-render.enabled=true \
                           --set ingress.backend-render.hosts[0].host=${BACKEND_RENDER_DOMAIN} \
                           --set ingress.backend-auth.enabled=true \
                           --set ingress.backend-auth.hosts[0].host=${BACKEND_AUTH_DOMAIN} \
                           --set ingress.frontend.enabled=true \
                           --set ingress.frontend.hosts[0].host=${FRONTEND_DOMAIN} \
                           --set databases.postgresql.host=${POSTGRES_HOST} \
                           --set databases.postgresql.port=${POSTGRES_PORT} \
                           --set databases.postgresql.database=${POSTGRES_DATABASE} \
                        """
                    )

                }
            }
        }
    }
}

