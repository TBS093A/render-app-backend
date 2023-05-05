# init static file for google monitor django app

    mkdir ./application/static

# run mongo cluster

    echo "### run mongo cluster"

    if [ -z "${DOCKER_PATH}" ]; 
    then
    
        ./up.mongo.cluster.sh

    else 
    
        DOCKER_PATH=${DOCKER_PATH} ./up.mongo.cluster.sh
    
    fi

# run render-app-frontend & render-app-backend & nginx
    # if cannot build use this:
        # docker-compose build --no-cache   

    echo "### run application pod"

    docker-compose -f ./docker-compose.yml up -d
    docker-compose -f ./docker-compose.yml ps

# generate swagger static files (render-app-backend)

    echo "### collect app-backend static"

    docker exec -it render-app-backend python manage.py collectstatic --no-input
