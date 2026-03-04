// ***** WARNING: expected sequence annotations are not necessarily complete (some sequences might be missing) ****


// EXPECTED: A000217, A161680
long long int gauss(int n){
    long long int ans = 0;
    for(int i = 0; i < n; i++){
        ans += i;
    }
    return ans;
}

// EXPECTED: A000004
int zero(int n){
    return 0;
}

// EXPECTED: A010701, A000004
int three(int n){
    return 3;
}
// EXPECTED: A010701
int threeoffset1(int n){
    if(n == 0){ return 0; }
    return 3;
}

// EXPECTED: A000035
int alternateoffset3(int n){
    if(n < 3){ return 0; }
    return n % 2;
} 

// EXPECTED: A000027
int naturalsoffset2(int n){
    if(n < 2){ return 0; }
    return n - 2;
}

// EXPECTED: A000027
int naturalsoffsetpos3(int n){
    return n + 3;
}

// EXPECTED: A000027, A005843
int evens(int n){
    return (n+1) * 2;
}

// EXPECTED: A000142
int factorialtransform(int n){
    int ans = 1;
    for(int i = 2; i <= n; i++){
        ans*=i; 
    }
    return (5 * ans) + 7;
}

int fakeout(int n){
    if (n < 6){ return n; }
    return n + 10000;
}

// EXPECTED: A161680
int choose2(int n){
    int num = 1;
    for (int i = 2; i <= n; i++){
        num*=i;
    }
    int denomL = 1;
    for (int i = 2; i <= n - 2; i++){
        denomL*=i;
    }
    int denomR = 2;

    return num / (denomL * denomR);
}
